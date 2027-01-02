#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <CoreData/CoreData.h>
#import <PencilKit/PencilKit.h>
#import <CommonCrypto/CommonDigest.h>
#import <Security/Security.h>

#include <arpa/inet.h>

// A rich link makes this Mac download the page to build its card. Refuse hosts
// that name this Mac or the local network: IP literals of any form, dotless
// names, localhost, and .local / .ts.net / .home.arpa / .internal names. A public name that resolves or
// redirects to a private address still passes; that needs DNS, not this check.
static BOOL NCRichLinkHostIsLocal(NSString *rawHost) {
    NSString *host = rawHost.lowercaseString;
    while ([host hasSuffix:@"."]) host = [host substringToIndex:host.length - 1];
    if ([host hasPrefix:@"["] || [host rangeOfString:@":"].location != NSNotFound) return YES;
    struct in_addr v4;
    if (!host.length || inet_aton(host.UTF8String, &v4) ||
        [host rangeOfString:@"."].location == NSNotFound) return YES;
    if ([host rangeOfString:@"%"].location != NSNotFound) return YES;
    for (NSString *suffix in @[@"localhost", @"local", @"ts.net", @"home.arpa", @"internal"]) {
        if ([host isEqualToString:suffix] ||
            [host hasSuffix:[@"." stringByAppendingString:suffix]]) return YES;
    }
    return NO;
}

// The host as typed, before NSURLComponents decodes escapes or turns punycode
// into Unicode (which percentEncodedHost then encodes again).
static NSString *NCRawURLHost(NSString *value) {
    NSRange separator = [value rangeOfString:@"://"];
    if (separator.location == NSNotFound) return @"";
    NSString *rest = [value substringFromIndex:NSMaxRange(separator)];
    NSUInteger end = [rest rangeOfCharacterFromSet:
        [NSCharacterSet characterSetWithCharactersInString:@"/?#"]].location;
    NSString *authority = end == NSNotFound ? rest : [rest substringToIndex:end];
    NSRange at = [authority rangeOfString:@"@" options:NSBackwardsSearch];
    return at.location == NSNotFound ? authority : [authority substringFromIndex:NSMaxRange(at)];
}

static NSURL *NCValidatedExternalURL(NSString *value, BOOL rich) {
    if (![value isKindOfClass:[NSString class]] || !value.length ||
        [value rangeOfString:@"\0"].location != NSNotFound) return nil;
    NSURLComponents *parts = [NSURLComponents componentsWithString:value];
    NSString *scheme = parts.scheme.lowercaseString;
    // The same allow-list as notesctl/url_policy.py: other schemes, such as
    // shortcuts:, smb:, or x-apple.systempreferences:, run or mount something
    // when the user clicks a link that looks harmless.
    if (!scheme.length || ![@[@"http", @"https", @"mailto", @"tel", @"applenotes", @"notes", @"mobilenotes",
                             @"notesctl", @"message", @"x-apple-reminderkit"] containsObject:scheme]) return nil;
    if (rich && ![@[@"http", @"https"] containsObject:scheme]) return nil;
    if ([@[@"http", @"https"] containsObject:scheme] && !parts.host.length) return nil;
    // parts.host is already decoded, so look for escapes in the typed host too,
    // as notesctl/url_policy.py does.
    if (rich && (NCRichLinkHostIsLocal(parts.host) ||
                 [NCRawURLHost(value) rangeOfString:@"%"].location != NSNotFound)) return nil;
    return parts.URL;
}

// A link that came from parsed Markdown or HTML, kept only when its URL is allowed.
static NSURL *NCAllowedParsedLink(id link) {
    NSString *text = [link isKindOfClass:[NSURL class]] ? [(NSURL *)link absoluteString]
        : ([link isKindOfClass:[NSString class]] ? link : nil);
    return text ? NCValidatedExternalURL(text, NO) : nil;
}
#import <objc/message.h>
#import <objc/runtime.h>
#import <dlfcn.h>
#include <math.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#define NOTESCTL_PRIVATE_PROTOCOL_VERSION 21

static const NSUInteger kMaxInputBytes = 8 * 1024 * 1024;
static const NSUInteger kMaxTableDimension = 1000;
static const NSUInteger kMaxTableCells = 10000;
static const NSUInteger kMaxSVGStrokes = 4096;
static const NSUInteger kMaxSVGPoints = 100000;
static const NSUInteger kMaxPaperKitShapes = 1000;
static const NSUInteger kMaxPaperKitPKDrawingBytes = 8 * 1024 * 1024;
static const NSUInteger kMaxPaperKitPreviewBytes = 16 * 1024 * 1024;
static const NSUInteger kMaxPaperKitChildStdoutBytes = 32 * 1024 * 1024;
static const NSUInteger kMaxPaperKitChildStderrBytes = 64 * 1024;
static const NSTimeInterval kPaperKitChildTimeoutSeconds = 15.0;
static const NSUInteger kMaxPaperKitPreviewDimension = 8192;
static const NSUInteger kMaxPaperKitPreviewPixels = 16 * 1024 * 1024;
static const double kMaxDrawingCoordinateMagnitude = 1000000.0;
static const double kMaxDrawingPointWidth = 10000.0;
static const NSUInteger kMaxSmartFolderQueryDepth = 64;
static const NSUInteger kMaxSmartFolderQueryNodes = 512;
static const NSUInteger kMaxSmartFolderQueryFilters = 256;
static const NSUInteger kMaxTagRequests = 128;
static const NSUInteger kMaxTagLength = 1024;
static NSInteger smartFolderType(id folder);
static void *gNotesSharedHandle = NULL;

static BOOL loadNotesSharedFramework(void) {
    if (gNotesSharedHandle) {
        return YES;
    }
    const char *paths[] = {
        "/System/Library/PrivateFrameworks/NotesShared.framework/NotesShared",
        "/System/Library/PrivateFrameworks/NotesShared.framework/Versions/A/NotesShared",
        NULL,
    };
    for (size_t i = 0; paths[i] != NULL; i++) {
        gNotesSharedHandle = dlopen(paths[i], RTLD_NOW);
        if (gNotesSharedHandle) {
            return YES;
        }
    }
    return NO;
}

static Class NCClass(NSString *name) {
    if (!loadNotesSharedFramework()) {
        return Nil;
    }
    return NSClassFromString(name);
}

static BOOL NCResponds(id obj, SEL sel) {
    return obj && sel && [obj respondsToSelector:sel];
}

static BOOL NCClassResponds(Class cls, SEL sel) {
    return cls && sel && [cls respondsToSelector:sel];
}

static BOOL NCIsJSONBoolean(id value) {
    return [value isKindOfClass:[NSNumber class]] &&
        CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
}

static id NCAllocInit(Class cls, SEL initSel, id arg) {
    if (!cls || !initSel) {
        return nil;
    }
    id obj = ((id (*)(id, SEL))objc_msgSend)(cls, @selector(alloc));
    if (!arg) {
        return ((id (*)(id, SEL))objc_msgSend)(obj, initSel);
    }
    return ((id (*)(id, SEL, id))objc_msgSend)(obj, initSel, arg);
}

static id NCAllocInit2(Class cls, SEL initSel, id arg1, id arg2) {
    if (!cls || !initSel) {
        return nil;
    }
    id obj = ((id (*)(id, SEL))objc_msgSend)(cls, @selector(alloc));
    return ((id (*)(id, SEL, id, id))objc_msgSend)(
        obj, initSel, arg1, arg2);
}

static id NCCall1(Class cls, SEL sel, id arg1) {
    if (!NCClassResponds(cls, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id))objc_msgSend)(cls, sel, arg1);
}

static id NCCall2(Class cls, SEL sel, id arg1, id arg2) {
    if (!NCClassResponds(cls, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id, id))objc_msgSend)(cls, sel, arg1, arg2);
}

static id NCCall3(Class cls, SEL sel, id arg1, id arg2, BOOL arg3) {
    if (!NCClassResponds(cls, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id, id, BOOL))objc_msgSend)(cls, sel, arg1, arg2, arg3);
}

static id NCCall4(
    Class cls,
    SEL sel,
    id arg1,
    id arg2,
    id arg3,
    id arg4
) {
    if (!NCClassResponds(cls, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id, id, id, id))objc_msgSend)(
        cls, sel, arg1, arg2, arg3, arg4);
}

static id NCInstance0(id obj, SEL sel) {
    if (!NCResponds(obj, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL))objc_msgSend)(obj, sel);
}

static id NCInstance1(id obj, SEL sel, id arg1) {
    if (!NCResponds(obj, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id))objc_msgSend)(obj, sel, arg1);
}

static id NCInstance2(id obj, SEL sel, id arg1, id arg2) {
    if (!NCResponds(obj, sel)) {
        return nil;
    }
    return ((id (*)(id, SEL, id, id))objc_msgSend)(obj, sel, arg1, arg2);
}

static void NCInstanceVoid0(id obj, SEL sel) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL))objc_msgSend)(obj, sel);
}

static void NCInstanceVoid1(id obj, SEL sel, id arg1) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, id))objc_msgSend)(obj, sel, arg1);
}

static void NCInstanceVoidBOOL(id obj, SEL sel, BOOL value) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, BOOL))objc_msgSend)(obj, sel, value);
}

// Attachment factories mix object and primitive arguments. Keep exact,
// selector-specific signatures here: using a generic id trampoline for a BOOL
// makes the callee read a pointer byte as a random flag on arm64.
static id NCCreateDataAttachment(
    id note,
    NSString *uti,
    NSData *data,
    NSString *filename
) {
    if (NCResponds(note, @selector(addAttachmentWithUTI:data:filename:updateFileBasedAttributes:analytics:regulatoryLogging:))) {
        typedef id (*Fn)(id, SEL, id, id, id, BOOL, BOOL, BOOL);
        return ((Fn)objc_msgSend)(
            note,
            @selector(addAttachmentWithUTI:data:filename:updateFileBasedAttributes:analytics:regulatoryLogging:),
            uti,
            data,
            filename,
            YES,
            NO,
            NO
        );
    }
    if (NCResponds(note, @selector(addAttachmentWithUTI:data:filename:))) {
        return ((id (*)(id, SEL, id, id, id))objc_msgSend)(
            note, @selector(addAttachmentWithUTI:data:filename:), uti, data, filename);
    }
    return nil;
}

static id NCCreateClassicDrawingAttachment(id note) {
    if (!NCResponds(note, @selector(addInlineDrawingAttachmentWithAnalytics:))) {
        return nil;
    }
    return ((id (*)(id, SEL, BOOL))objc_msgSend)(
        note, @selector(addInlineDrawingAttachmentWithAnalytics:), NO);
}

static BOOL NCInstanceBOOL0(id obj, SEL sel) {
    if (!NCResponds(obj, sel)) {
        return NO;
    }
    return ((BOOL (*)(id, SEL))objc_msgSend)(obj, sel);
}

static NSUInteger NCInstanceUInteger0(id obj, SEL sel) {
    if (!NCResponds(obj, sel)) {
        return 0;
    }
    return ((NSUInteger (*)(id, SEL))objc_msgSend)(obj, sel);
}

static void NCInstanceVoidNSUInteger(id obj, SEL sel, NSUInteger value) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, NSUInteger))objc_msgSend)(obj, sel, value);
}

static unsigned int NCInstanceUnsignedInt0(id obj, SEL sel) {
    if (!NCResponds(obj, sel)) {
        return 0;
    }
    return ((unsigned int (*)(id, SEL))objc_msgSend)(obj, sel);
}

static void NCInstanceVoidUnsignedInt(id obj, SEL sel, unsigned int value) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, unsigned int))objc_msgSend)(obj, sel, value);
}

static void NCInstanceVoidShort(id obj, SEL sel, short value) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, short))objc_msgSend)(obj, sel, value);
}

static void NCInstanceVoidAttributedAtIndex(id obj, SEL sel, id attributedString, NSUInteger index) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    ((void (*)(id, SEL, id, NSUInteger))objc_msgSend)(obj, sel, attributedString, index);
}

static void NCInstanceVoidReplaceRange(id obj, SEL sel, NSRange range, id attributedString) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    typedef void (*Fn)(id, SEL, NSRange, id);
    ((Fn)objc_msgSend)(obj, sel, range, attributedString);
}

static void NCInstanceVoidReplaceRangeString(id obj, SEL sel, NSRange range, NSString *string) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    typedef void (*Fn)(id, SEL, NSRange, id);
    ((Fn)objc_msgSend)(obj, sel, range, string);
}

static void NCInstanceVoidSetAttributesRange(id obj, SEL sel, NSDictionary *attributes, NSRange range) {
    if (!NCResponds(obj, sel)) {
        return;
    }
    typedef void (*Fn)(id, SEL, id, NSRange);
    ((Fn)objc_msgSend)(obj, sel, attributes, range);
}

static NSString * const kTTStyleAttribute = @"TTStyle";
static NSString * const kTTHintsAttribute = @"TTHints";
static NSString * const kTTEmphasisAttribute = @"TTEmphasis";
static NSString * const kTTSuperscriptAttribute = @"NSSuperScript";  // 1 raised, -1 lowered
static NSString * const kTTUnderlineAttribute = @"TTUnderline";
static NSString * const kTTStrikethroughAttribute = @"TTStrikethrough";
// Custom text color: real notes store an NSColor/CGColor under the "TTColor"
// attribute. Bold/italic use the TTHints bitmask while named highlights use
// TTEmphasis values 1–5 (Purple/Pink/Orange/Mint/Blue); both mappings were
// verified against real-store notes via dump_attributes.
static NSString * const kTTColorAttribute = @"TTColor";

// Named highlight colors map to TTEmphasis values (AttributeRun field 14).
static NSNumber *highlightCodeForColorName(NSString *color) {
    static NSDictionary<NSString *, NSNumber *> *map = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        map = @{
            @"Purple": @1,
            @"Pink": @2,
            @"Orange": @3,
            @"Mint": @4,
            @"Blue": @5,
        };
    });
    return [color isKindOfClass:[NSString class]] ? map[color] : nil;
}

static const NSUInteger kTTStyleTitle = 0;      // ICTTParagraphStyle.style for the note Title
static const NSUInteger kTTStyleHeading = 1;
static const NSUInteger kTTStyleSubheading = 2;
static const NSUInteger kTTStyleMonospaced = 4; // code / monospaced paragraph
static const NSUInteger kTTStyleBulleted = 100;
static const NSUInteger kTTStyleDashed = 101;
static const NSUInteger kTTStyleNumbered = 102;
static const NSUInteger kTTStyleChecklist = 103;
static const NSUInteger kTTStyleBody = 3;       // default body paragraph (verified against real notes)

static const NSUInteger kTTHintsBold = 1;
static const NSUInteger kTTHintsItalic = 2;

static NSString * const kLinkInlineUTI = @"com.apple.notes.inlinetextattachment.link";

static NSString *gContextInitPath = nil;
static NSString *gContextInitError = nil;
static id gNoteContext = nil;
// When NOTESCTL_PRIVATE_STORE is present, every action uses one canonical,
// identity-pinned copy-store target. The same snapshot drives Core Data and
// every attachment/media directory redirect.
static NSString *gValidatedPrivateStorePath = nil;
static id gValidatedPrivateStoreResourceIdentifier = nil;
static BOOL gScopeGuardActive = NO;
static NSString *gScopeGuardSaveConflictCode = nil;
static NSArray<NSManagedObject *> *gScopeGuardObjects = nil;

static void scopeEnlistGuardObjectsForSave(NSManagedObjectContext *moc);
static NSString *scopeTestSaveBarrier(void);

static NSDictionary *withPushState(NSDictionary *result);

static void output(NSDictionary *dict) {
    dict = withPushState(dict);
    NSData *data = [NSJSONSerialization dataWithJSONObject:dict options:0 error:nil];
    if (!data) {
        return;
    }
    NSString *text = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    if (text) {
        fprintf(stdout, "%s\n", [text UTF8String]);
    }
}

static void failWithCode(NSString *code, NSString *message) {
    output(@{
        @"status": @"error",
        @"code": code ?: @"internal_error",
        @"message": message ?: @"Unknown error",
    });
    exit(1);
}

static NSInteger runtimeMacOSMajorVersion(void) {
    return [[NSProcessInfo processInfo] operatingSystemVersion].majorVersion;
}

static BOOL actionSupportedOnMacOSMajor(NSString *action, NSInteger majorVersion) {
    return majorVersion >= 27 ||
        (![@"add_section_link" isEqualToString:action] &&
         ![@"add_paper" isEqualToString:action]);
}

static void requireRuntimeFeatureForAction(NSString *action) {
    if (actionSupportedOnMacOSMajor(action, runtimeMacOSMajorVersion())) {
        return;
    }
    if ([action isEqualToString:@"add_section_link"]) {
        failWithCode(
            @"unsupported_os",
            @"Section-link chips require macOS 27 or later"
        );
    }
    if ([action isEqualToString:@"add_paper"]) {
        failWithCode(
            @"unsupported_os",
            @"Paper authoring requires macOS 27 or later"
        );
    }
}

static void validateAddPaperSource(NSString *action, NSDictionary *cmd) {
    if (![action isEqualToString:@"add_paper"]) {
        return;
    }
    if (cmd[@"svg"] != nil) {
        failWithCode(
            @"invalid_request",
            @"add_paper accepts normalized drawing only; raw svg is not supported"
        );
    }
    id drawing = cmd[@"drawing"];
    if (drawing == nil) {
        failWithCode(@"invalid_request", @"add_paper requires drawing");
    }
    if (![drawing isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"add_paper drawing must be an object");
    }
}

static void failException(NSString *prefix, NSException *exception) {
    NSString *reason = exception.reason ?: exception.name ?: @"Unknown Objective-C exception";
    failWithCode(@"internal_error", [NSString stringWithFormat:@"%@: %@", prefix ?: @"Objective-C exception", reason]);
}

static NSString *objectIdentifier(id obj) {
    if (!obj) {
        return @"";
    }
    @try {
        if ([obj respondsToSelector:@selector(valueForKey:)]) {
            id ident = [obj valueForKey:@"identifier"];
            if ([ident isKindOfClass:[NSString class]] && [ident length]) {
                return ident;
            }
        }
        id uuid = NCInstance0(obj, @selector(uuid));
        if ([uuid isKindOfClass:[NSUUID class]]) {
            NSString *text = [uuid UUIDString];
            if (text.length) {
                return text;
            }
        }
        NSString *contentIdentifier = NCInstance0(obj, @selector(contentIdentifier));
        if ([contentIdentifier isKindOfClass:[NSString class]] && contentIdentifier.length) {
            return contentIdentifier;
        }
    } @catch (__unused NSException *exception) {
    }
    return @"";
}

// ICNoteContext never builds its Core Data stack in a headless (non-GUI) process
// -- its managedObjectContext/persistentContainer stay nil even with Full Disk
// Access. So we build our own NSManagedObjectContext from NotesShared's own
// managed object model (NoteData.mom) over the real NoteStore.sqlite, using
// ICPersistentContainer.standardStoreOptions (persistent-history tracking +
// remote-change notifications) so Notes.app and CloudKit observe our writes.

static NSString *canonicalStorePath(NSString *path);
static BOOL canonicalStorePathsReferToSameFile(NSString *canonicalLeft, NSString *canonicalRight);

static NSString *liveStorePath(void) {
    return [NSHomeDirectory() stringByAppendingPathComponent:
            @"Library/Group Containers/group.com.apple.notes/NoteStore.sqlite"];
}

// The alternate database this process was pointed at, or nil for the live
// library. NOTESCTL_STORE_PATH is the CLI's read override. It gets the same
// copy-store boundary as NOTESCTL_PRIVATE_STORE, so a write can never put the
// note in one library and its attachment files in another.
static NSString *alternateStoreOverride(void) {
    NSDictionary<NSString *, NSString *> *env = [[NSProcessInfo processInfo] environment];
    NSString *privateStore = env[@"NOTESCTL_PRIVATE_STORE"];
    if ([privateStore isKindOfClass:[NSString class]] && privateStore.length > 0) {
        return privateStore;
    }
    NSString *readOverride = env[@"NOTESCTL_STORE_PATH"];
    if (![readOverride isKindOfClass:[NSString class]] || readOverride.length == 0 ||
        canonicalStorePathsReferToSameFile(
            canonicalStorePath(readOverride), canonicalStorePath(liveStorePath()))) {
        return nil;
    }
    return readOverride;
}

static NSString *resolveStorePath(void) {
    // The private-store preflight validates and snapshots its target before any
    // Core Data initialization.  Use that target instead of resolving the
    // environment path again, where a swapped symlink could select the live
    // Notes database after the guard has run.
    if (gValidatedPrivateStorePath.length > 0) {
        return gValidatedPrivateStorePath;
    }
    NSString *override = alternateStoreOverride();
    if (override.length > 0) {
        return [override stringByExpandingTildeInPath];
    }
    return liveStorePath();
}

static NSString *canonicalStorePath(NSString *path) {
    NSString *expanded = [path stringByExpandingTildeInPath];
    if (![expanded isAbsolutePath]) {
        expanded = [[[NSFileManager defaultManager] currentDirectoryPath]
                    stringByAppendingPathComponent:expanded];
    }
    return [[expanded stringByStandardizingPath] stringByResolvingSymlinksInPath];
}

static BOOL canonicalStorePathsReferToSameFile(NSString *canonicalLeft, NSString *canonicalRight) {
    if ([canonicalLeft isEqualToString:canonicalRight]) {
        return YES;
    }

    // Resource identifiers also catch hard links to the live database.
    id leftIdentifier = nil;
    id rightIdentifier = nil;
    NSURL *leftURL = [NSURL fileURLWithPath:canonicalLeft];
    NSURL *rightURL = [NSURL fileURLWithPath:canonicalRight];
    BOOL gotLeft = [leftURL getResourceValue:&leftIdentifier
                                      forKey:NSURLFileResourceIdentifierKey
                                       error:nil];
    BOOL gotRight = [rightURL getResourceValue:&rightIdentifier
                                        forKey:NSURLFileResourceIdentifierKey
                                         error:nil];
    return gotLeft && gotRight && leftIdentifier && [leftIdentifier isEqual:rightIdentifier];
}

static id storeResourceIdentifier(NSString *path) {
    id identifier = nil;
    NSURL *url = [NSURL fileURLWithPath:path];
    if (![url getResourceValue:&identifier
                        forKey:NSURLFileResourceIdentifierKey
                         error:nil]) {
        return nil;
    }
    return identifier;
}

static BOOL validatedPrivateStoreIsUnchanged(void) {
    if (gValidatedPrivateStorePath.length == 0) {
        return YES;
    }
    BOOL isDirectory = NO;
    if (![[NSFileManager defaultManager] fileExistsAtPath:gValidatedPrivateStorePath
                                               isDirectory:&isDirectory] || isDirectory) {
        return NO;
    }
    id currentIdentifier = storeResourceIdentifier(gValidatedPrivateStorePath);
    if (!currentIdentifier ||
        ![currentIdentifier isEqual:gValidatedPrivateStoreResourceIdentifier]) {
        return NO;
    }
    NSString *liveStore = canonicalStorePath(liveStorePath());
    return !canonicalStorePathsReferToSameFile(gValidatedPrivateStorePath, liveStore);
}

static NSString *requireExplicitPrivateCopyStore(void) {
    NSString *copyStore = alternateStoreOverride();
    if (copyStore.length == 0) {
        failWithCode(@"invalid_request", @"This action requires an explicit NOTESCTL_PRIVATE_STORE copy");
    }
    NSString *liveStore = liveStorePath();
    // Resolve each path once.  The same canonical copy-store path that passes
    // this check is later handed to Core Data.
    NSString *canonicalCopyStore = canonicalStorePath(copyStore);
    NSString *canonicalLiveStore = canonicalStorePath(liveStore);
    BOOL isDirectory = NO;
    BOOL copyStoreExists = [[NSFileManager defaultManager] fileExistsAtPath:canonicalCopyStore
                                                                isDirectory:&isDirectory];
    if (!copyStoreExists || isDirectory) {
        failWithCode(@"invalid_request", @"NOTESCTL_PRIVATE_STORE must name an existing copy-store file");
    }
    if (canonicalStorePathsReferToSameFile(canonicalCopyStore, canonicalLiveStore)) {
        failWithCode(@"invalid_request", @"NOTESCTL_PRIVATE_STORE refuses the live Apple Notes store and its aliases");
    }
    id resourceIdentifier = storeResourceIdentifier(canonicalCopyStore);
    if (!resourceIdentifier) {
        failWithCode(@"invalid_request", @"NOTESCTL_PRIVATE_STORE could not identify the copy-store file");
    }
    gValidatedPrivateStoreResourceIdentifier = resourceIdentifier;
    return canonicalCopyStore;
}

static NSManagedObjectModel *notesManagedObjectModel(void) {
    NSBundle *bundle = [NSBundle bundleWithPath:@"/System/Library/PrivateFrameworks/NotesShared.framework"];
    NSString *momPath = [bundle pathForResource:@"NoteData" ofType:@"mom"];
    if (!momPath) {
        momPath = @"/System/Library/PrivateFrameworks/NotesShared.framework/Resources/NoteData.mom";
    }
    NSURL *momURL = [NSURL fileURLWithPath:momPath];
    return [[NSManagedObjectModel alloc] initWithContentsOfURL:momURL];
}

static NSDictionary *notesStoreOptions(void) {
    Class container = NCClass(@"ICPersistentContainer");
    NSDictionary *options = nil;
    @try {
        if (NCClassResponds(container, @selector(standardStoreOptions))) {
            options = ((id (*)(id, SEL))objc_msgSend)(container, @selector(standardStoreOptions));
        }
    } @catch (__unused NSException *exception) {
        options = nil;
    }
    if (![options isKindOfClass:[NSDictionary class]]) {
        options = @{
            NSMigratePersistentStoresAutomaticallyOption: @YES,
            NSInferMappingModelAutomaticallyOption: @YES,
            NSPersistentHistoryTrackingKey: @YES,
            NSPersistentStoreRemoteChangeNotificationPostOptionKey: @YES,
        };
    }
    return options;
}

static NSManagedObjectContext *buildManagedObjectContext(NSString **pathOut, NSString **errorOut) {
    if (!loadNotesSharedFramework()) {
        if (errorOut) {
            const char *dlError = dlerror();
            *errorOut = dlError ? [NSString stringWithUTF8String:dlError] : @"Could not dlopen NotesShared.framework";
        }
        return nil;
    }
    NSManagedObjectModel *model = notesManagedObjectModel();
    if (!model) {
        if (errorOut) {
            *errorOut = @"Could not load NotesShared NoteData.mom managed object model";
        }
        return nil;
    }
    NSString *storePath = resolveStorePath();
    NSURL *storeURL = [NSURL fileURLWithPath:storePath];
    if (!validatedPrivateStoreIsUnchanged()) {
        if (errorOut) {
            *errorOut = @"Private copy store changed after validation";
        }
        return nil;
    }
    if (![[NSFileManager defaultManager] fileExistsAtPath:storePath]) {
        if (errorOut) {
            *errorOut = [NSString stringWithFormat:@"NoteStore.sqlite not found at %@", storePath];
        }
        return nil;
    }
    NSPersistentStoreCoordinator *psc = [[NSPersistentStoreCoordinator alloc] initWithManagedObjectModel:model];
    NSError *storeError = nil;
    NSPersistentStore *store = [psc addPersistentStoreWithType:NSSQLiteStoreType
                                                configuration:nil
                                                          URL:storeURL
                                                      options:notesStoreOptions()
                                                        error:&storeError];
    if (!store) {
        if (errorOut) {
            NSString *detail = storeError.localizedDescription ?: @"unknown error";
            // A permission error here is the classic missing-FDA symptom.
            if (storeError.code == 513 || [detail rangeOfString:@"permission" options:NSCaseInsensitiveSearch].location != NSNotFound) {
                *errorOut = [NSString stringWithFormat:@"Cannot open Notes store (grant Full Disk Access to this process): %@", detail];
            } else {
                *errorOut = [NSString stringWithFormat:@"Cannot open Notes store: %@", detail];
            }
        }
        return nil;
    }
    if (!validatedPrivateStoreIsUnchanged()) {
        [psc removePersistentStore:store error:nil];
        if (errorOut) {
            *errorOut = @"Private copy store changed while Core Data opened it";
        }
        return nil;
    }
    NSManagedObjectContext *moc = [[NSManagedObjectContext alloc] initWithConcurrencyType:NSMainQueueConcurrencyType];
    moc.persistentStoreCoordinator = psc;
    moc.mergePolicy = NSMergeByPropertyObjectTrumpMergePolicy;
    if (pathOut) {
        *pathOut = [NSString stringWithFormat:@"NSManagedObjectContext(NoteData.mom @ %@)", storePath];
    }
    return moc;
}

static id sharedNoteContext(void) {
    if (gNoteContext) {
        return gNoteContext;
    }
    NSString *path = nil;
    NSString *error = nil;
    gNoteContext = buildManagedObjectContext(&path, &error);
    gContextInitPath = [path copy];
    gContextInitError = [error copy];
    return gNoteContext;
}

static void requireContext(void) {
    if (sharedNoteContext()) {
        return;
    }
    NSString *message = gContextInitError ?: @"Notes Core Data context is unavailable in this process";
    if (gContextInitPath.length) {
        message = [NSString stringWithFormat:@"%@ (bootstrap: %@)", message, gContextInitPath];
    }
    failWithCode(@"context_unavailable", message);
}

// Defined with the CloudKit push-scheduling notes further down.
static BOOL commitContext(NSManagedObjectContext *moc, NSError **error);

static void editCleanupInsertedObjects(NSManagedObjectContext *moc);
static BOOL objectIsShared(id object);

static void saveContext(id context) {
    @try {
        if ([context isKindOfClass:[NSManagedObjectContext class]]) {
            NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
            if (!moc.hasChanges) {
                return;
            }
            // Every failure below drops the unsaved rows. Attachments inserted
            // by this run may already have media and previews on disk; remove
            // those too, or they stay behind with no owner.
            if (!validatedPrivateStoreIsUnchanged()) {
                editCleanupInsertedObjects(moc);
                failWithCode(@"store_changed", @"Private copy store changed before save");
            }
            if (gScopeGuardActive) {
                NSString *barrierError = scopeTestSaveBarrier();
                if (barrierError.length) {
                    editCleanupInsertedObjects(moc);
                    [moc rollback];
                    failWithCode(@"test_barrier_failed", barrierError);
                }
                scopeEnlistGuardObjectsForSave(moc);
            }
            id previousPolicy = moc.mergePolicy;
            if (gScopeGuardActive) {
                moc.mergePolicy = NSErrorMergePolicy;
            }
            NSError *error = nil;
            BOOL saved = commitContext(moc, &error);
            moc.mergePolicy = previousPolicy;
            if (!saved) {
                BOOL conflict =
                    error.userInfo[NSPersistentStoreSaveConflictsErrorKey] != nil ||
                    error.userInfo[@"conflictList"] != nil;
                editCleanupInsertedObjects(moc);
                [moc rollback];
                failWithCode(
                    conflict && gScopeGuardActive
                        ? (gScopeGuardSaveConflictCode ?: @"scope_conflict")
                        : @"save_failed",
                    conflict && gScopeGuardActive
                        ? @"Guarded Notes scope changed before save"
                        : (error.localizedDescription ?: @"Core Data save failed")
                );
            }
            if (!validatedPrivateStoreIsUnchanged()) {
                failWithCode(@"store_changed", @"Private copy store changed during save");
            }
            return;
        }
        if (NCResponds(context, @selector(saveImmediately))) {
            NCInstanceVoid0(context, @selector(saveImmediately));
            return;
        }
        if (NCResponds(context, @selector(save))) {
            NCInstanceVoid0(context, @selector(save));
        }
    } @catch (__unused NSException *exception) {
        failException(@"NotesShared save failed", exception);
    }
}

// Fetch a managed object of `entity` whose `identifier` attribute matches.
static id fetchByIdentifier(id context, NSString *entity, NSString *identifier) {
    if (![context isKindOfClass:[NSManagedObjectContext class]] || identifier.length == 0) {
        return nil;
    }
    NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
    NSFetchRequest *request = [NSFetchRequest fetchRequestWithEntityName:entity];
    request.predicate = [NSPredicate predicateWithFormat:@"identifier == %@", identifier];
    request.fetchLimit = 1;
    NSError *error = nil;
    NSArray *results = [moc executeFetchRequest:request error:&error];
    return results.firstObject;
}

static NSArray *fetchAll(id context, NSString *entity) {
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        return @[];
    }
    NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
    NSFetchRequest *request = [NSFetchRequest fetchRequestWithEntityName:entity];
    NSError *error = nil;
    NSArray *results = [moc executeFetchRequest:request error:&error];
    return results ?: @[];
}

static BOOL objectMarkedForDeletion(id obj) {
    @try {
        if ([obj respondsToSelector:@selector(valueForKey:)]) {
            id v = [obj valueForKey:@"markedForDeletion"];
            return [v respondsToSelector:@selector(boolValue)] && [v boolValue];
        }
    } @catch (__unused NSException *exception) {
    }
    return NO;
}

static BOOL managedObjectsRepresentSameRecord(id left, id right) {
    if (!left || !right) {
        return NO;
    }
    if (left == right || [left isEqual:right]) {
        return YES;
    }
    if ([left isKindOfClass:[NSManagedObject class]] && [right isKindOfClass:[NSManagedObject class]]) {
        NSManagedObjectID *leftID = [(NSManagedObject *)left objectID];
        NSManagedObjectID *rightID = [(NSManagedObject *)right objectID];
        if (leftID && rightID && [leftID isEqual:rightID]) {
            return YES;
        }
    }
    NSString *leftIdentifier = objectIdentifier(left);
    NSString *rightIdentifier = objectIdentifier(right);
    return leftIdentifier.length && rightIdentifier.length && [leftIdentifier isEqualToString:rightIdentifier];
}

static BOOL accountMatchesReference(id account, NSString *accountRef) {
    if (!account || !accountRef.length) {
        return NO;
    }
    NSString *identifier = objectIdentifier(account);
    if (identifier.length && [identifier caseInsensitiveCompare:accountRef] == NSOrderedSame) {
        return YES;
    }
    NSMutableArray<NSString *> *names = [NSMutableArray array];
    @try {
        id name = [account valueForKey:@"name"];
        if ([name isKindOfClass:[NSString class]] && [(NSString *)name length]) {
            [names addObject:name];
        }
    } @catch (__unused NSException *exception) {
    }
    id localizedName = NCInstance0(account, @selector(localizedName));
    if ([localizedName isKindOfClass:[NSString class]] && [(NSString *)localizedName length]) {
        [names addObject:localizedName];
    }
    id accountName = NCInstance0(account, @selector(accountName));
    if ([accountName isKindOfClass:[NSString class]] && [(NSString *)accountName length]) {
        [names addObject:accountName];
    }
    for (NSString *name in names) {
        if ([accountRef isEqualToString:name]) {
            return YES;
        }
    }
    return NO;
}

static id resolveAccount(NSString *accountRef, id context) {
    NSArray *accounts = fetchAll(context, @"ICAccount");
    if (![accountRef isKindOfClass:[NSString class]] || accountRef.length == 0) {
        // Default: the account Notes itself treats as default, the one a new
        // note from Notes.app lands in. Fetch order is unspecified, so the
        // first active account is only the last resort.
        Class accountClass = NCClass(@"ICAccount");
        id preferred = nil;
        @try {
            if (accountClass && NCClassResponds(accountClass, @selector(defaultAccountInContext:))) {
                preferred = NCCall1(accountClass, @selector(defaultAccountInContext:), context);
            }
        } @catch (__unused NSException *exception) {
            preferred = nil;
        }
        if (preferred && !objectMarkedForDeletion(preferred)) {
            return preferred;
        }
        for (id a in accounts) {
            if (!objectMarkedForDeletion(a)) {
                return a;
            }
        }
        return accounts.firstObject;
    }
    for (id candidate in accounts) {
        if (!objectMarkedForDeletion(candidate) && accountMatchesReference(candidate, accountRef)) {
            return candidate;
        }
    }
    return nil;
}

static NSString *folderTitle(id folder) {
    @try {
        NSString *title = [folder valueForKey:@"title"];
        if ([title isKindOfClass:[NSString class]]) {
            return title;
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static id folderAccount(id folder) {
    if (!folder) {
        return nil;
    }
    id account = NCInstance0(folder, @selector(account));
    if (account) {
        return account;
    }
    @try {
        return [folder valueForKey:@"account"];
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static BOOL folderBelongsToAccount(id folder, id account) {
    return !account || managedObjectsRepresentSameRecord(folderAccount(folder), account);
}

static BOOL folderIsTrash(id folder);

// A folder a title or default may name: not deleted and not a Recently
// Deleted folder. An explicit identifier can still reach any folder.
static BOOL folderIsActiveForLookup(id folder) {
    return folder && !objectMarkedForDeletion(folder) && !folderIsTrash(folder);
}

// The one active folder with this exact title, within `account` when one is
// given. Several matches, for example "Notes" in iCloud and in On My Mac,
// are refused rather than resolved by fetch order.
static id folderMatchingTitle(NSString *title, id account, id context) {
    if (!title.length) {
        return nil;
    }
    NSMutableArray *matches = [NSMutableArray array];
    for (id folder in fetchAll(context, @"ICFolder")) {
        if (!folderIsActiveForLookup(folder)) {
            continue;
        }
        if (folderBelongsToAccount(folder, account) && [title isEqualToString:folderTitle(folder)]) {
            [matches addObject:folder];
        }
    }
    if (matches.count > 1) {
        failWithCode(
            @"ambiguous_folder",
            [NSString stringWithFormat:
                @"Folder title \"%@\" matches %lu folders; name the account or use the folder identifier",
                title, (unsigned long)matches.count]
        );
    }
    return matches.firstObject;
}

// The folder a new note lands in when none is named: the account's own
// default folder, as Notes.app uses. Title lookup and the first plain folder
// remain as fallbacks; none of them may be a trash or smart folder.
static id defaultFolderForAccount(id account, id context) {
    id folder = nil;
    @try {
        if (NCResponds(account, @selector(defaultFolder))) {
            folder = NCInstance0(account, @selector(defaultFolder));
        }
    } @catch (__unused NSException *exception) {
        folder = nil;
    }
    if (folderIsActiveForLookup(folder) && smartFolderType(folder) != 2 &&
        folderBelongsToAccount(folder, account)) {
        return folder;
    }
    for (id candidate in fetchAll(context, @"ICFolder")) {
        if (folderIsActiveForLookup(candidate) && smartFolderType(candidate) != 2 &&
            folderBelongsToAccount(candidate, account) &&
            [@"Notes" isEqualToString:folderTitle(candidate)]) {
            return candidate;
        }
    }
    for (id candidate in fetchAll(context, @"ICFolder")) {
        if (folderIsActiveForLookup(candidate) && smartFolderType(candidate) != 2 &&
            folderBelongsToAccount(candidate, account)) {
            return candidate;
        }
    }
    return nil;
}

static id resolveFolder(NSString *folderRef, NSString *accountRef, id context) {
    id account = nil;
    if ([accountRef isKindOfClass:[NSString class]] && accountRef.length) {
        account = resolveAccount(accountRef, context);
        if (!account) {
            failWithCode(@"invalid_request", @"Account not found");
        }
    }
    if (![folderRef isKindOfClass:[NSString class]] || folderRef.length == 0) {
        return defaultFolderForAccount(account ?: resolveAccount(nil, context), context);
    }
    // Folder identifiers are not always UUIDs (e.g. "DefaultFolder-CloudKit"),
    // so always try an identifier match before falling back to the title.
    // UUID-shaped references are identifiers, never display names: normalize
    // their case once and fail closed instead of title-matching another folder.
    NSUUID *folderUUID = [[NSUUID alloc] initWithUUIDString:folderRef];
    NSString *identifierRef = folderUUID
        ? folderUUID.UUIDString.uppercaseString
        : folderRef;
    id folder = fetchByIdentifier(context, @"ICFolder", identifierRef);
    if (folder) {
        if (account && !folderBelongsToAccount(folder, account)) {
            failWithCode(@"invalid_request", @"Folder does not belong to the requested account");
        }
        return folder;
    }
    if (folderUUID) {
        return nil;
    }
    return folderMatchingTitle(folderRef, account, context);
}

// Smart folders are virtual query containers. Notes.app never uses them as a
// physical parent for notes or child folders. Rejecting them here also closes
// the only NotesCTL-internal way to invalidate an empty-smart-folder delete
// after its pre-save relationship scan. An explicit identifier can also name
// Recently Deleted or a folder already deleted; a note or folder placed there
// is purged or hidden, so neither is a destination (delete_note trashes notes
// through trashFolderForNote instead).
static BOOL editBoolForSelector(id object, SEL selector);

static id resolvePhysicalDestinationFolder(
    NSString *folderRef,
    NSString *accountRef,
    id context
) {
    id folder = resolveFolder(folderRef, accountRef, context);
    // iCloud rejects anything a view-only participant adds to a shared folder.
    if (folder && editBoolForSelector(folder, @selector(isSharedReadOnly))) {
        failWithCode(
            @"unsupported_folder",
            @"A shared folder you can only view cannot be a destination"
        );
    }
    if (folder && smartFolderType(folder) == 2) {
        failWithCode(
            @"unsupported_folder",
            @"Smart folders cannot be physical note or folder destinations"
        );
    }
    if (folder && (objectMarkedForDeletion(folder) || folderIsTrash(folder))) {
        failWithCode(
            @"unsupported_folder",
            @"Deleted and Recently Deleted folders cannot be destinations; use delete to trash a note"
        );
    }
    return folder;
}

static id resolveNote(NSString *identifier, id context) {
    if (!identifier.length) {
        return nil;
    }
    return fetchByIdentifier(context, @"ICNote", identifier);
}

// Replace the whole note body with `attributed`, or append when `append` is YES.
// Mutates the note's own ICTTMergeableAttributedString (the only content API
// available headlessly), then regenerates the derived title/snippet and lets the
// managed object context persist it.
static void mutateNoteBody(id note, NSAttributedString *attributed, BOOL append, BOOL prepend) {
    if (!note) {
        return;
    }
    @try {
        id mergeable = NCInstance0(note, @selector(mergeableString));
        if (![mergeable isKindOfClass:[NSMutableAttributedString class]] &&
            ![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
            failWithCode(@"internal_error", @"Note text storage is not editable in this process");
        }
        NCInstanceVoid0(note, @selector(beginEditing));
        NSUInteger length = [(NSAttributedString *)mergeable length];
        NSRange target;
        if (append) {
            target = NSMakeRange(length, 0);
        } else if (prepend) {
            target = NSMakeRange(0, 0);
        } else {
            target = NSMakeRange(0, length);
        }
        ((void (*)(id, SEL, NSRange, id))objc_msgSend)(mergeable, @selector(replaceCharactersInRange:withAttributedString:), target, attributed);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
            ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, YES);
        }
    } @catch (NSException *exception) {
        failException(@"Could not set note content", exception);
    }
}

static id newParagraphStyle(NSUInteger styleValue, id todo);
static id composeCreateTableAttachment(id note, NSDictionary *block, NSMutableArray<NSString *> *warnings);
static id newDividerInlineAttachment(id note);
static NSAttributedString *attachmentGlyphAttributedString(id attachment);
static void applyAttributesToMergeableString(id mergeable, NSDictionary *attributes, NSRange range);
static void insertAttributedStringAtEndOfNote(id note, NSAttributedString *insertion);
static NSString *normalizedParagraphText(NSString *text);
static void insertAttributedStringAfterMatchingParagraph(id note, NSAttributedString *insertion, NSString *match);

// Style the note's first paragraph as the Title (ICTTParagraphStyle style=0) so a
// created note's title renders as the big Title heading, not plain body text.
static void applyTitleStyleToFirstParagraph(id note) {
    @try {
        id mergeable = NCInstance0(note, @selector(mergeableString));
        if (![mergeable respondsToSelector:@selector(attributedString)]) {
            return;
        }
        id asObj = NCInstance0(mergeable, @selector(attributedString));
        NSString *full = [asObj isKindOfClass:[NSAttributedString class]] ? [(NSAttributedString *)asObj string] : nil;
        if (![full isKindOfClass:[NSString class]] || full.length == 0) {
            return;
        }
        NSRange firstLine = [full rangeOfString:@"\n"];
        NSRange titleRange = NSMakeRange(0, firstLine.location == NSNotFound ? full.length : firstLine.location);
        if (titleRange.length == 0) {
            return;
        }
        id titleStyle = newParagraphStyle(kTTStyleTitle, nil);
        if (!titleStyle) {
            return;
        }
        NCInstanceVoid0(note, @selector(beginEditing));
        applyAttributesToMergeableString(mergeable, @{ kTTStyleAttribute: titleStyle }, titleRange);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
    } @catch (__unused NSException *exception) {
    }
}

static NSAttributedString *attributedForTitleBody(NSString *title, NSString *body) {
    NSString *safeTitle = [title isKindOfClass:[NSString class]] ? title : @"";
    NSString *safeBody = [body isKindOfClass:[NSString class]] ? body : @"";
    NSString *combined = safeBody.length ? [NSString stringWithFormat:@"%@\n%@", safeTitle, safeBody] : safeTitle;
    return [[NSAttributedString alloc] initWithString:combined];
}

static void setNotePlainContent(id note, NSString *title, NSString *body) {
    mutateNoteBody(note, attributedForTitleBody(title, body), NO, NO);
}

static NSArray<NSString *> *stringArray(id value, NSString *field) {
    if (!value || value == [NSNull null]) {
        return @[];
    }
    if ([value isKindOfClass:[NSString class]]) {
        NSString *trimmed = [(NSString *)value stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        return trimmed.length ? @[trimmed] : @[];
    }
    if (![value isKindOfClass:[NSArray class]]) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must be a string or array of strings", field]);
    }
    NSMutableArray<NSString *> *result = [NSMutableArray array];
    for (id item in (NSArray *)value) {
        if (![item isKindOfClass:[NSString class]]) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must contain only strings", field]);
        }
        NSString *trimmed = [(NSString *)item stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (trimmed.length) {
            [result addObject:trimmed];
        }
    }
    return result;
}

static id noteAccount(id note) {
    if (!note) {
        return nil;
    }
    @try {
        id account = NCInstance0(note, @selector(account));
        if (account) {
            return account;
        }
        id folder = NCInstance0(note, @selector(folder));
        if (folder) {
            return NCInstance0(folder, @selector(account));
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static BOOL noteMatchesFolderAccount(id note, NSString *folderRef, NSString *accountRef, id context) {
    if (accountRef.length) {
        id account = noteAccount(note);
        id resolved = resolveAccount(accountRef, context);
        if (!account || !resolved ||
            !managedObjectsRepresentSameRecord(account, resolved)) {
            return NO;
        }
    }
    if (folderRef.length) {
        id folder = NCInstance0(note, @selector(folder));
        id resolvedFolder = resolveFolder(folderRef, accountRef, context);
        if (!folder || !resolvedFolder ||
            !managedObjectsRepresentSameRecord(folder, resolvedFolder)) {
            return NO;
        }
    }
    return YES;
}

// Child objects (attachments) created externally must have their change count
// bumped or the CloudKit mirror never uploads them: the note syncs but the
// attachment doesn't, so the card stays a spinner on other devices. Never bump an
// ICAttachmentPreviewImage: Notes never pushes it as a record of its own (its
// -needsToBePushedToCloud returns NO); its PNG rides inside the parent
// attachment's record, so a bump only leaves it "pending" for good.
static void bumpCloudChangeCount(id obj, NSString *reason) {
    if (!obj) {
        return;
    }
    @try {
        if (NCResponds(obj, @selector(updateChangeCountWithReason:))) {
            NCInstanceVoid1(obj, @selector(updateChangeCountWithReason:), reason ?: @"notesctl");
        } else if (NCResponds(obj, @selector(updateModificationDateAndChangeCount))) {
            NCInstanceVoid0(obj, @selector(updateModificationDateAndChangeCount));
        }
    } @catch (__unused NSException *exception) {
    }
}

// --- CloudKit push scheduling -------------------------------------------
//
// Only Notes.app can upload: CloudKit refuses the "com.apple.notes" container
// to a process without Notes' private entitlements. This helper can save a
// change and make sure Notes.app takes it. How Notes.app decides (macOS 27.2):
//
//   * An object is due when its cloudState.currentLocalVersion is above
//     latestVersionSyncedToCloud, which -updateChangeCountWithReason: arranges.
//   * A running Notes.app merges our save from persistent history and queues
//     every changed object, then checks each one in the upload worker's own
//     context. That context lives as long as Notes.app and only takes in saves
//     made inside Notes.app. Once it has uploaded a note it keeps that copy, so
//     for a later helper write it reads the old version numbers, logs "already
//     pushed the latest version" and drops the note. New notes are not affected.
//   * The full sync at the next launch finds whatever is still due.
//
// So commitContext() asks a running Notes.app to save the note itself, with one
// Apple event that sets the note's name to its own name. No value changes, and
// neither does the modification date, but that save brings the worker's copy,
// text included, up to date.
static NSString *const kNCNotesBundleIdentifier = @"com.apple.Notes";

static NSRunningApplication *runningNotesApp(void) {
    @try {
        return [NSRunningApplication
            runningApplicationsWithBundleIdentifier:kNCNotesBundleIdentifier].firstObject;
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

// Whether the entitled sync host (Notes.app) is currently running.
static BOOL cloudSyncHostIsRunning(void) {
    return runningNotesApp() != nil;
}

static NSAppleEventDescriptor *scriptingObject(
    OSType type, OSType form, NSAppleEventDescriptor *key, NSAppleEventDescriptor *container
) {
    NSAppleEventDescriptor *record = [NSAppleEventDescriptor recordDescriptor];
    [record setDescriptor:[NSAppleEventDescriptor descriptorWithTypeCode:type] forKeyword:keyAEDesiredClass];
    [record setDescriptor:[NSAppleEventDescriptor descriptorWithEnumCode:form] forKeyword:keyAEKeyForm];
    [record setDescriptor:key forKeyword:keyAEKeyData];
    [record setDescriptor:container forKeyword:keyAEContainer];
    return [record coerceToDescriptorType:typeObjectSpecifier];
}

// Sends `set name of note id X to name of note id X` for each note. It never
// waits for a reply, never shows a permission prompt, cannot launch Notes.app (the
// target is a process, not a bundle), and gives a stuck Notes.app one second.
// YES when Notes.app was sent them all.
static BOOL askNotesToSave(NSArray<NSString *> *noteURIs) {
    if (!noteURIs.count) {
        return YES;
    }
    NSRunningApplication *notes = runningNotesApp();
    // Checked on macOS 27 only. A copy store is not the library Notes.app has open.
    if (!notes || runtimeMacOSMajorVersion() < 27 || gValidatedPrivateStorePath.length) {
        return NO;
    }
    NSAppleEventDescriptor *target =
        [NSAppleEventDescriptor descriptorWithProcessIdentifier:notes.processIdentifier];
    BOOL sent = YES;
    for (NSString *uri in noteURIs) {
        NSAppleEventDescriptor *note = scriptingObject(
            'note', formUniqueID, [NSAppleEventDescriptor descriptorWithString:uri],
            [NSAppleEventDescriptor nullDescriptor]);
        NSAppleEventDescriptor *name = scriptingObject(
            formPropertyID, formPropertyID, [NSAppleEventDescriptor descriptorWithTypeCode:pName], note);
        NSAppleEventDescriptor *event = [NSAppleEventDescriptor
            appleEventWithEventClass:kAECoreSuite eventID:kAESetData targetDescriptor:target
                            returnID:kAutoGenerateReturnID transactionID:kAnyTransactionID];
        [event setParamDescriptor:name forKeyword:keyDirectObject];
        [event setParamDescriptor:name forKeyword:keyAEData];
        sent = AESendMessage(event.aeDesc, NULL,
                             kAENoReply | kAENeverInteract | kAEDoNotPromptForUserConsent,
                             60) == noErr && sent;
    }
    return sent;
}

// Set by commitContext() so results can report it. NO until a save happens.
static BOOL gCloudPushScheduled = NO;
static BOOL gCloudPushObserved = NO;

// The one place a write is committed. A request counts if it reaches Notes.app
// before the save that follows its merge of our change. Another change can bring
// that merge forward, so ask on both sides of the commit: merges are at least
// 0.1 s apart, so one cannot beat both.
static BOOL commitContext(NSManagedObjectContext *moc, NSError **error) {
    NSMutableArray<NSString *> *changedNotes = [NSMutableArray array];
    BOOL left = NO;  // something Notes.app is not asked about
    for (NSManagedObject *object in [moc.updatedObjects setByAddingObjectsFromSet:moc.insertedObjects]) {
        NSString *entity = object.entity.name;
        if ([entity isEqualToString:@"ICNote"] && !object.isInserted) {
            // Not checked on shared or locked notes, so those are left alone.
            if (objectIsShared(object) || editBoolForSelector(object, @selector(isPasswordProtected))) {
                left = YES;
            } else {
                [changedNotes addObject:object.objectID.URIRepresentation.absoluteString];
            }
        } else if ([entity isEqualToString:@"ICFolder"]) {
            // Moving a note also touches its folders. Only a folder with a new
            // change count has something of its own to upload.
            left = left || [[object valueForKey:@"cloudState"] hasChanges];
        }
    }
    askNotesToSave(changedNotes);
    BOOL saved = [moc save:error];
    if (saved) {
        BOOL scheduled = askNotesToSave(changedNotes) && !left;
        scheduled = scheduled || !cloudSyncHostIsRunning();
        gCloudPushScheduled = scheduled && (gCloudPushScheduled || !gCloudPushObserved);
        gCloudPushObserved = YES;
    }
    return saved;
}

// "queued"   -> Notes.app is closed and uploads it at its next launch, or is
//               running and was asked to upload it now.
// "stranded" -> Notes.app is running and was not asked: a folder change, a shared
//               or locked note, no Automation permission, or macOS 26. It uploads
//               once Notes.app changes that object itself or restarts.
// "unknown"  -> nothing was saved in this run, so there is nothing to account for.
static NSString *cloudPushStateString(void) {
    if (!gCloudPushObserved) {
        return @"unknown";
    }
    return gCloudPushScheduled ? @"queued" : @"stranded";
}

// Called for every result, so each saved change says how it will reach iCloud.
static NSDictionary *withPushState(NSDictionary *result) {
    if (!gCloudPushObserved || result[@"pushState"] || [result[@"status"] isEqual:@"error"]) {
        return result;
    }
    NSMutableDictionary *full = [result mutableCopy];
    full[@"pushScheduled"] = @(gCloudPushScheduled);
    full[@"pushState"] = cloudPushStateString();
    return full;
}

// A folder's parent pointer is a CloudKit last-writer-wins field. ICFolder
// keeps its timestamp in `parentModificationDate`, and the sync engine reads
// that back through -parentCloudObjectModificationDate when it merges an
// incoming server record in -[ICFolder mergeParentFromRecord:]. The sanctioned
// +newFolderInParentFolder: factory wires up the Core Data relationship but
// leaves the timestamp nil, so a folder we create looks infinitely stale: the
// first server echo wins the comparison, the parent reference is dropped, and
// the folder pops back out to the account root minutes later. ICNote never hits
// this because its factory stamps the equivalent `folderModificationDate` at
// birth, which is why helper note writes are durable and folder nesting is not.
// Stamp the folder timestamp ourselves so our parent survives the round trip.
static BOOL stampFolderParentReference(id folder) {
    if (!NCResponds(folder, @selector(setParentModificationDate:))) {
        return NO;
    }
    @try {
        NCInstanceVoid1(folder, @selector(setParentModificationDate:), [NSDate date]);
    } @catch (__unused NSException *exception) {
        return NO;
    }
    return YES;
}

// A note's folder pointer is the same CloudKit last-writer-wins field class as
// a folder's parent pointer: ICNote keeps its timestamp in
// `folderModificationDate`, and the sync engine compares it against the server
// record when merging an incoming folder reference. The ICNote factory stamps
// it at creation — which is why freshly created notes land durably — but
// -setFolder: alone does not restamp it, so a helper-moved note still carries
// its creation-time timestamp and the first server echo can win the comparison
// and bounce the note back to its old folder. Stamp the timestamp ourselves on
// every move so the new folder reference survives the round trip.
static BOOL stampNoteFolderReference(id note) {
    if (!NCResponds(note, @selector(setFolderModificationDate:))) {
        return NO;
    }
    @try {
        NCInstanceVoid1(note, @selector(setFolderModificationDate:), [NSDate date]);
    } @catch (__unused NSException *exception) {
        return NO;
    }
    return YES;
}

// A folder's title is a third field of the same last-writer-wins class, keyed on
// `dateForLastTitleModification`. -[ICFolder(CloudKit)
// mergeCloudKitRecord:accountID:approach:mergeableFieldState:] reads the server
// record's "TitleModificationDate" and takes the incoming title whenever the
// local timestamp is nil, or whenever the server's is later per
// -ic_isLaterThanDate:; -[ICNoteMergePolicy resolveConflictingFolder:with:] runs
// the same comparison for Core Data conflicts. -[ICFolder setTitle:] is a bare
// KVO-wrapped primitive setter that never touches the timestamp, and no ICFolder
// factory stamps it either, so a helper rename leaves it nil and loses twice:
// the local folder looks infinitely stale, so the first server echo reverts the
// rename, and -makeCloudKitRecordForApproach:mergeableFieldState: omits
// "TitleModificationDate" from the outgoing record entirely when it is nil, so
// peers have nothing to compare and keep the old title. Stamp it on every rename
// so the new title wins in both directions.
// The Recently Deleted folder for a note's account, created when the account
// has none yet, or nil if this build of NotesShared cannot provide one.
static id trashFolderForNote(id note) {
    id account = noteAccount(note);
    if (!account) {
        return nil;
    }
    @try {
        if (NCResponds(account, @selector(trashFolder))) {
            id trash = NCInstance0(account, @selector(trashFolder));
            if (trash) {
                return trash;
            }
        }
        if (NCResponds(account, @selector(createTrashFolder))) {
            // -createTrashFolder returns void. Reading its return register as
            // an object hands ARC whatever the callee left there, so create
            // the folder, then ask the account for it.
            NCInstanceVoid0(account, @selector(createTrashFolder));
            return NCInstance0(account, @selector(trashFolder));
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static BOOL folderIsTrash(id folder) {
    if (!folder) {
        return NO;
    }
    @try {
        if (NCResponds(folder, @selector(isTrashFolder))) {
            return NCInstanceBOOL0(folder, @selector(isTrashFolder));
        }
    } @catch (__unused NSException *exception) {
    }
    @try {
        id type = [folder valueForKey:@"folderType"];
        return [type respondsToSelector:@selector(integerValue)] && [type integerValue] == 1;
    } @catch (__unused NSException *exception) {
    }
    return NO;
}

#pragma mark - Native scope guards

static NSString *scopeUUIDString(id value, NSString *field) {
    if (![value isKindOfClass:[NSString class]] || ![(NSString *)value length]) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ must be a non-empty UUID string", field]
        );
    }
    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:(NSString *)value];
    if (!uuid) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ must be a UUID", field]
        );
    }
    return [[uuid UUIDString] uppercaseString];
}

static NSString *scopeFolderIdentifierString(id value, NSString *field) {
    if (![value isKindOfClass:[NSString class]] || ![(NSString *)value length]) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ must be a non-empty folder identifier", field]
        );
    }
    NSString *identifier = (NSString *)value;
    if (identifier.length > 1024 ||
        ![identifier isEqualToString:
            [identifier stringByTrimmingCharactersInSet:
                [NSCharacterSet whitespaceAndNewlineCharacterSet]]] ||
        [identifier rangeOfCharacterFromSet:
            [NSCharacterSet controlCharacterSet]].location != NSNotFound) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ is not a stable folder identifier", field]
        );
    }
    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:identifier];
    return uuid ? uuid.UUIDString.uppercaseString : identifier;
}

static NSString *scopeObjectFolderIdentifier(id object, NSString *role, NSString *code) {
    NSString *identifier = objectIdentifier(object);
    if (!identifier.length || identifier.length > 1024 ||
        [identifier rangeOfCharacterFromSet:
            [NSCharacterSet controlCharacterSet]].location != NSNotFound) {
        failWithCode(
            code ?: @"scope_conflict",
            [NSString stringWithFormat:@"%@ has no stable folder identity", role]
        );
    }
    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:identifier];
    return uuid ? uuid.UUIDString.uppercaseString : identifier;
}

static void scopeRefreshObject(id object, NSString *role, NSString *code) {
    if (![object isKindOfClass:[NSManagedObject class]]) {
        failWithCode(
            code ?: @"scope_conflict",
            [NSString stringWithFormat:@"%@ is unavailable in Core Data", role]
        );
    }
    NSManagedObject *managed = (NSManagedObject *)object;
    NSManagedObjectContext *moc = managed.managedObjectContext;
    if (!moc || managed.objectID.isTemporaryID || managed.isDeleted) {
        failWithCode(
            code ?: @"scope_conflict",
            [NSString stringWithFormat:@"%@ left the native context", role]
        );
    }
    @try {
        [moc refreshObject:managed mergeChanges:YES];
    } @catch (NSException *exception) {
        failWithCode(
            code ?: @"scope_conflict",
            [NSString stringWithFormat:@"Could not refresh %@: %@",
                                       role, exception.reason ?: exception.name]
        );
    }
}

static id scopeFolderParent(id folder) {
    if ([folder isKindOfClass:[NSManagedObject class]]) {
        NSManagedObject *managed = (NSManagedObject *)folder;
        NSDictionary *relationships = managed.entity.relationshipsByName;
        for (NSString *key in @[@"parent", @"parentFolder"]) {
            if (!relationships[key]) {
                continue;
            }
            @try {
                id parent = [managed valueForKey:key];
                return parent == [NSNull null] ? nil : parent;
            } @catch (NSException *exception) {
                failWithCode(
                    @"scope_conflict",
                    [NSString stringWithFormat:
                        @"Could not inspect guarded folder ancestry: %@",
                        exception.reason ?: exception.name]
                );
            }
        }
    }
    for (NSString *selectorName in @[@"parentFolder", @"parent"]) {
        SEL selector = NSSelectorFromString(selectorName);
        if (NCResponds(folder, selector)) {
            @try {
                id parent = NCInstance0(folder, selector);
                return parent == [NSNull null] ? nil : parent;
            } @catch (NSException *exception) {
                failWithCode(
                    @"scope_conflict",
                    [NSString stringWithFormat:
                        @"Could not inspect guarded folder ancestry: %@",
                        exception.reason ?: exception.name]
                );
            }
        }
    }
    failWithCode(
        @"scope_conflict",
        @"Guarded folder ancestry is unavailable on this macOS version"
    );
    return nil;
}

static void scopeAddGuardObject(
    id object,
    NSMutableDictionary<NSString *, NSManagedObject *> *objects
) {
    if (![object isKindOfClass:[NSManagedObject class]]) {
        failWithCode(
            @"scope_conflict",
            @"A guarded Notes object is unavailable in the helper Core Data context"
        );
    }
    NSManagedObject *managed = (NSManagedObject *)object;
    NSString *uri = managed.objectID.URIRepresentation.absoluteString;
    if (!uri.length) {
        failWithCode(@"scope_conflict", @"A guarded Notes object has no stable identity");
    }
    objects[uri] = managed;
}

static id scopeRequiredAttribute(
    id object,
    NSString *key,
    NSString *role,
    NSString *code
) {
    if (![object isKindOfClass:[NSManagedObject class]] ||
        ![(NSManagedObject *)object entity].attributesByName[key]) {
        failWithCode(
            code,
            [NSString stringWithFormat:@"Cannot inspect %@ %@", role, key]
        );
    }
    @try {
        id value = [(NSManagedObject *)object valueForKey:key];
        if (!value || value == [NSNull null]) {
            failWithCode(
                code,
                [NSString stringWithFormat:@"Cannot inspect %@ %@", role, key]
            );
        }
        return value;
    } @catch (NSException *exception) {
        failWithCode(
            code,
            [NSString stringWithFormat:@"Cannot inspect %@ %@: %@",
                                       role, key,
                                       exception.reason ?: exception.name]
        );
    }
    return nil;
}

static BOOL scopeRequiredBoolAttribute(
    id object,
    NSString *key,
    NSString *role,
    NSString *code
) {
    id value = scopeRequiredAttribute(object, key, role, code);
    if (![value respondsToSelector:@selector(boolValue)]) {
        failWithCode(code, [NSString stringWithFormat:@"%@ %@ is invalid", role, key]);
    }
    return [value boolValue];
}

static NSInteger scopeRequiredIntegerAttribute(
    id object,
    NSString *key,
    NSString *role,
    NSString *code
) {
    id value = scopeRequiredAttribute(object, key, role, code);
    if (![value respondsToSelector:@selector(integerValue)]) {
        failWithCode(code, [NSString stringWithFormat:@"%@ %@ is invalid", role, key]);
    }
    return [value integerValue];
}

static void scopeRequireActiveFolder(
    id folder,
    NSString *role,
    NSString *code
) {
    if (!folder ||
        ![folder isKindOfClass:[NSManagedObject class]] ||
        [(NSManagedObject *)folder isDeleted] ||
        scopeRequiredBoolAttribute(folder, @"markedForDeletion", role, code) ||
        scopeRequiredIntegerAttribute(folder, @"folderType", role, code) == 1) {
        failWithCode(
            code,
            [NSString stringWithFormat:@"%@ is missing, deleted, or Recently Deleted", role]
        );
    }
}

static void scopeCheckFolderAncestry(
    id folder,
    NSSet<NSString *> *forbidden,
    NSMutableDictionary<NSString *, NSManagedObject *> *objects,
    NSString *role,
    NSString *leafConflictCode
) {
    NSMutableSet<NSString *> *seen = [NSMutableSet set];
    id current = folder;
    for (NSUInteger depth = 0; current && depth < 256; depth++) {
        NSString *stateCode = depth == 0
            ? (leafConflictCode ?: @"scope_conflict")
            : @"scope_conflict";
        scopeRefreshObject(current, role, stateCode);
        scopeRequireActiveFolder(current, role, stateCode);
        NSString *identifier = scopeObjectFolderIdentifier(
            current, role, @"scope_conflict"
        );
        if ([seen containsObject:identifier]) {
            failWithCode(@"scope_conflict", @"Guarded folder ancestry contains a cycle");
        }
        [seen addObject:identifier];
        if ([forbidden containsObject:identifier]) {
            failWithCode(
                @"scope_conflict",
                [NSString stringWithFormat:
                    @"%@ is inside forbidden folder %@", role, identifier]
            );
        }
        scopeAddGuardObject(current, objects);
        current = scopeFolderParent(current);
    }
    if (current) {
        failWithCode(@"scope_conflict", @"Guarded folder ancestry exceeds 256 levels");
    }
}

static id scopeRequireNote(
    NSString *identifier,
    NSString *expectedFolderIdentifier,
    NSSet<NSString *> *forbidden,
    id context,
    NSMutableDictionary<NSString *, NSManagedObject *> *objects
) {
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"revision_conflict", @"Guarded note no longer exists");
    }
    scopeRefreshObject(note, @"Guarded note", @"revision_conflict");
    if ([(NSManagedObject *)note isDeleted] ||
        scopeRequiredBoolAttribute(
            note, @"markedForDeletion", @"Guarded note", @"revision_conflict"
        )) {
        failWithCode(@"revision_conflict", @"Guarded note is deleted or trashed");
    }
    id folder = nil;
    @try {
        folder = NCInstance0(note, @selector(folder));
    } @catch (NSException *exception) {
        failWithCode(
            @"revision_conflict",
            [NSString stringWithFormat:@"Could not inspect guarded note folder: %@",
                                       exception.reason ?: exception.name]
        );
    }
    if (!folder) {
        failWithCode(
            @"revision_conflict",
            @"Guarded note is folderless or in Recently Deleted"
        );
    }
    scopeRefreshObject(folder, @"Guarded note folder", @"revision_conflict");
    scopeRequireActiveFolder(
        folder, @"Guarded note folder", @"revision_conflict"
    );
    NSString *actualFolderIdentifier = scopeObjectFolderIdentifier(
        folder, @"Guarded note folder", @"revision_conflict"
    );
    if (![actualFolderIdentifier isEqualToString:expectedFolderIdentifier]) {
        failWithCode(
            @"revision_conflict",
            @"Guarded note current folder identifier changed"
        );
    }
    scopeAddGuardObject(note, objects);
    scopeCheckFolderAncestry(
        folder,
        forbidden,
        objects,
        @"Guarded note current folder",
        @"revision_conflict"
    );
    return note;
}

static NSSet<NSString *> *scopePrimaryNoteActions(void) {
    static NSSet<NSString *> *actions;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        actions = [NSSet setWithArray:@[
            @"set_pinned", @"move_note", @"delete_note", @"add_table",
            @"add_url_attachment", @"add_paper", @"add_attachment",
            @"add_checklist", @"set_checklist_item", @"set_rich_body",
            @"append_rich", @"compose_note", @"edit_note",
            @"highlight_text", @"add_link", @"add_section_link",
            @"set_paragraph_uuid", @"add_tags", @"remove_tags",
        ]];
    });
    return actions;
}

// handleComposeNote creates a note when `mode` is missing or not a string,
// so the guard must read the request the same way: otherwise it checks an
// existing note while the handler creates one in an unchecked folder.
static BOOL scopeComposeCreates(NSDictionary *cmd) {
    id mode = cmd[@"mode"];
    return ![mode isKindOfClass:[NSString class]] || [mode isEqualToString:@"create"];
}

static NSArray<NSString *> *scopeReferencedNoteIdentifiers(
    NSString *action,
    NSDictionary *cmd
) {
    NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
    if ([scopePrimaryNoteActions() containsObject:action]) {
        BOOL needsPrimary = YES;
        if ([action isEqualToString:@"compose_note"] && scopeComposeCreates(cmd)) {
            needsPrimary = NO;
        }
        if ([@[@"add_url_attachment", @"add_paper", @"add_attachment",
               @"set_rich_body"] containsObject:action] && cmd[@"identifier"] == nil) {
            needsPrimary = NO;
        }
        if (needsPrimary) {
            NSString *identifier = scopeUUIDString(
                cmd[@"identifier"],
                [NSString stringWithFormat:@"%@ identifier", action]
            );
            [identifiers addObject:identifier];
        }
    }
    if ([action isEqualToString:@"delete_note"] && cmd[@"guardIdentifier"] != nil) {
        [identifiers addObject:scopeUUIDString(cmd[@"guardIdentifier"], @"guardIdentifier")];
    }
    if ([action isEqualToString:@"add_section_link"]) {
        NSString *target = cmd[@"target"] ?: cmd[@"identifier"];
        [identifiers addObject:scopeUUIDString(target, @"add_section_link target")];
    }
    return [[NSOrderedSet orderedSetWithArray:identifiers] array];
}

static id scopeDestinationFolder(
    NSString *action,
    NSDictionary *cmd,
    id context
) {
    id reference = nil;
    BOOL requiresReference = NO;
    if ([action isEqualToString:@"move_note"]) {
        reference = cmd[@"folder"];
        requiresReference = YES;
    } else if ([action isEqualToString:@"create_note"] ||
               ([action isEqualToString:@"compose_note"] && scopeComposeCreates(cmd)) ||
               ([@[@"add_url_attachment", @"add_paper", @"add_attachment",
                   @"set_rich_body"] containsObject:action] &&
                cmd[@"identifier"] == nil)) {
        reference = cmd[@"folder"];
        requiresReference = YES;
    } else if (([action isEqualToString:@"create_folder"] ||
                [action isEqualToString:@"create_smart_folder"]) &&
               cmd[@"parent"] != nil) {
        reference = cmd[@"parent"];
        requiresReference = YES;
    } else if ([action isEqualToString:@"rename_folder"]) {
        reference = cmd[@"identifier"];
        requiresReference = YES;
    }
    if (!requiresReference) {
        return nil;
    }
    // A display name or an omitted default could resolve to a different folder
    // when the handler resolves it again. Full scope therefore binds the
    // action itself to the same exact stable identifier that appears in
    // folders[]. Apple default folders use non-UUID CloudKit identifiers.
    NSString *identifier = scopeFolderIdentifierString(
        reference, @"guarded destination folder reference"
    );
    return fetchByIdentifier(context, @"ICFolder", identifier);
}

static void scopeEnlistGuardObjectsForSave(NSManagedObjectContext *moc) {
    if (!gScopeGuardActive || !gScopeGuardObjects.count) {
        return;
    }
    for (NSManagedObject *object in gScopeGuardObjects) {
        if (![object isKindOfClass:[NSManagedObject class]] ||
            object.managedObjectContext != moc || object.isDeleted) {
            [moc rollback];
            failWithCode(
                gScopeGuardSaveConflictCode ?: @"scope_conflict",
                @"A guarded Notes object left the save context"
            );
        }
        if ([moc.insertedObjects containsObject:object] ||
            [moc.updatedObjects containsObject:object]) {
            continue;
        }
        NSDictionary *attributes = object.entity.attributesByName;
        BOOL enlisted = NO;
        for (NSString *key in @[
            @"identifier", @"title", @"modificationDate",
            @"dateForLastTitleModification", @"folderModificationDate",
        ]) {
            if (!attributes[key]) {
                continue;
            }
            id stableValue = nil;
            @try {
                stableValue = [object valueForKey:key];
                if (!stableValue || stableValue == [NSNull null]) {
                    continue;
                }
                [object setValue:stableValue forKey:key];
                [moc processPendingChanges];
            } @catch (__unused NSException *exception) {
                continue;
            }
            if ([moc.updatedObjects containsObject:object]) {
                enlisted = YES;
                break;
            }
        }
        if (!enlisted) {
            [moc rollback];
            failWithCode(
                gScopeGuardSaveConflictCode ?: @"scope_conflict",
                @"A guarded Notes object cannot participate in optimistic locking"
            );
        }
    }
}

static void validateScopeGuard(
    NSString *action,
    NSDictionary *cmd,
    id context
) {
    id scopeValue = cmd[@"scopeGuard"];
    id directValue = cmd[@"ifFolderIdentifier"];
    if (scopeValue == nil && directValue == nil) {
        return;
    }
    if (scopeValue != nil && directValue != nil) {
        failWithCode(
            @"invalid_request",
            @"scopeGuard and ifFolderIdentifier are mutually exclusive"
        );
    }
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        failWithCode(@"context_unavailable", @"Scope guards require a Core Data context");
    }
    NSMutableDictionary<NSString *, NSManagedObject *> *objects =
        [NSMutableDictionary dictionary];
    if (directValue != nil) {
        NSString *expectedFolder = scopeFolderIdentifierString(
            directValue, @"ifFolderIdentifier"
        );
        NSArray<NSString *> *referenced = scopeReferencedNoteIdentifiers(action, cmd);
        if (referenced.count != 1) {
            failWithCode(
                @"invalid_request",
                @"ifFolderIdentifier requires exactly one existing-note mutation target; use scopeGuard for multi-note actions"
            );
        }
        scopeRequireNote(
            referenced.firstObject,
            expectedFolder,
            [NSSet set],
            context,
            objects
        );
        gScopeGuardActive = YES;
        gScopeGuardSaveConflictCode = @"revision_conflict";
        gScopeGuardObjects = objects.allValues;
        return;
    }

    if (![scopeValue isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"scopeGuard must be an object");
    }
    NSDictionary *scope = scopeValue;
    NSSet *allowed = [NSSet setWithArray:@[
        @"notes", @"folders", @"forbiddenFolderIdentifiers",
    ]];
    for (id key in scope) {
        if (![key isKindOfClass:[NSString class]] || ![allowed containsObject:key]) {
            failWithCode(@"invalid_request", @"scopeGuard contains an unknown field");
        }
    }
    NSArray *noteSpecs = scope[@"notes"] ?: @[];
    NSArray *folderValues = scope[@"folders"] ?: @[];
    NSArray *forbiddenValues = scope[@"forbiddenFolderIdentifiers"] ?: @[];
    if (![noteSpecs isKindOfClass:[NSArray class]] ||
        ![folderValues isKindOfClass:[NSArray class]] ||
        ![forbiddenValues isKindOfClass:[NSArray class]] ||
        (noteSpecs.count == 0 && folderValues.count == 0)) {
        failWithCode(
            @"invalid_request",
            @"scopeGuard requires notes and folders arrays with at least one guarded object"
        );
    }
    NSMutableSet<NSString *> *forbidden = [NSMutableSet set];
    for (NSUInteger index = 0; index < forbiddenValues.count; index++) {
        [forbidden addObject:scopeFolderIdentifierString(
            forbiddenValues[index],
            [NSString stringWithFormat:@"scopeGuard.forbiddenFolderIdentifiers[%lu]",
                                       (unsigned long)index]
        )];
    }
    NSMutableDictionary<NSString *, NSString *> *noteFolders =
        [NSMutableDictionary dictionary];
    for (NSUInteger index = 0; index < noteSpecs.count; index++) {
        id value = noteSpecs[index];
        if (![value isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_request", @"scopeGuard.notes entries must be objects");
        }
        NSDictionary *spec = value;
        NSSet *noteAllowed = [NSSet setWithArray:@[
            @"identifier", @"expectedFolderIdentifier",
        ]];
        for (id key in spec) {
            if (![key isKindOfClass:[NSString class]] ||
                ![noteAllowed containsObject:key]) {
                failWithCode(
                    @"invalid_request",
                    @"scopeGuard.notes entry contains an unknown field"
                );
            }
        }
        NSString *identifier = scopeUUIDString(
            spec[@"identifier"], @"scopeGuard note identifier"
        );
        NSString *folderIdentifier = scopeFolderIdentifierString(
            spec[@"expectedFolderIdentifier"],
            @"scopeGuard expectedFolderIdentifier"
        );
        if (noteFolders[identifier] != nil) {
            failWithCode(@"invalid_request", @"scopeGuard note identifiers must be unique");
        }
        noteFolders[identifier] = folderIdentifier;
    }
    NSMutableSet<NSString *> *folderIdentifiers = [NSMutableSet set];
    for (NSUInteger index = 0; index < folderValues.count; index++) {
        NSString *identifier = scopeFolderIdentifierString(
            folderValues[index],
            [NSString stringWithFormat:@"scopeGuard.folders[%lu]",
                                       (unsigned long)index]
        );
        if ([folderIdentifiers containsObject:identifier]) {
            failWithCode(@"invalid_request", @"scopeGuard folder identifiers must be unique");
        }
        [folderIdentifiers addObject:identifier];
    }

    NSArray<NSString *> *referencedNotes = scopeReferencedNoteIdentifiers(action, cmd);
    for (NSString *identifier in referencedNotes) {
        NSString *expectedFolder = noteFolders[identifier];
        if (!expectedFolder) {
            failWithCode(
                @"scope_conflict",
                [NSString stringWithFormat:
                    @"scopeGuard does not cover referenced note %@", identifier]
            );
        }
    }
    for (NSString *identifier in noteFolders) {
        scopeRequireNote(
            identifier,
            noteFolders[identifier],
            forbidden,
            context,
            objects
        );
    }
    for (NSString *identifier in folderIdentifiers) {
        id folder = fetchByIdentifier(context, @"ICFolder", identifier);
        if (!folder) {
            failWithCode(@"scope_conflict", @"A guarded folder no longer exists");
        }
        scopeCheckFolderAncestry(
            folder, forbidden, objects, @"Guarded destination folder",
            @"scope_conflict"
        );
    }
    id destination = scopeDestinationFolder(action, cmd, context);
    BOOL destinationRequired =
        [action isEqualToString:@"move_note"] ||
        [action isEqualToString:@"create_note"] ||
        [action isEqualToString:@"rename_folder"] ||
        ([action isEqualToString:@"compose_note"] && scopeComposeCreates(cmd)) ||
        ([@[@"add_url_attachment", @"add_paper", @"add_attachment",
            @"set_rich_body"] containsObject:action] && cmd[@"identifier"] == nil) ||
        (([action isEqualToString:@"create_folder"] ||
          [action isEqualToString:@"create_smart_folder"]) && cmd[@"parent"] != nil);
    if (destinationRequired) {
        if (!destination) {
            failWithCode(@"scope_conflict", @"Guarded destination folder cannot be resolved");
        }
        NSString *destinationIdentifier = scopeObjectFolderIdentifier(
            destination, @"Guarded destination folder", @"scope_conflict"
        );
        if (![folderIdentifiers containsObject:destinationIdentifier]) {
            failWithCode(
                @"scope_conflict",
                [NSString stringWithFormat:
                    @"scopeGuard does not cover destination folder %@",
                    destinationIdentifier]
            );
        }
    }
    gScopeGuardActive = YES;
    gScopeGuardSaveConflictCode = @"scope_conflict";
    gScopeGuardObjects = objects.allValues;
}

static BOOL stampFolderTitleModification(id folder) {
    if (!NCResponds(folder, @selector(setDateForLastTitleModification:))) {
        return NO;
    }
    @try {
        NCInstanceVoid1(folder, @selector(setDateForLastTitleModification:), [NSDate date]);
    } @catch (__unused NSException *exception) {
        return NO;
    }
    return YES;
}

// A shared note records which iCloud user each writer of its text belongs to,
// and Notes names the author of a change from that record. Notes.app adds only
// its own writers on save (-[ICNote updateDeviceReplicaIDsToUserIDIfNeeded]).
// This process writes under an ID of its own, new on every run, so text it
// adds has no author until that ID is added here. The Notes version goes in
// with it, as Notes.app does for its writers: a user with a writer that has no
// version reads as a user whose Notes version is unknown.
//
// Each run that writes a shared note adds about 200 bytes to the note, and
// Notes never removes an entry. Past the limit, text goes in without an
// author, as it did before this record was kept.
static const NSUInteger kNCSharedNoteWriterLimit = 500;

static void claimSharedNoteWriter(id note) {
    if (!NCResponds(note, @selector(isSharedViaICloud)) ||
        !((BOOL (*)(id, SEL))objc_msgSend)(note, @selector(isSharedViaICloud))) {
        return;
    }
    id userID = NCInstance0(
        NCInstance0(note, NSSelectorFromString(@"cloudAccount")),
        NSSelectorFromString(@"userRecordName"));
    id writer = NCInstance0(
        NCInstance0(note, @selector(mergeableString)), NSSelectorFromString(@"replicaUUID"));
    NSArray *writers = NCInstance0(
        NCInstance0(note, NSSelectorFromString(@"replicaIDToUserID")), @selector(allKeys));
    SEL currentVersion = NSSelectorFromString(@"currentNotesVersion");
    if (!userID || !writer || writers.count >= kNCSharedNoteWriterLimit ||
        ![[note class] respondsToSelector:currentVersion]) {
        return;
    }
    long long version = ((long long (*)(id, SEL))objc_msgSend)([note class], currentVersion);
    ((BOOL (*)(id, SEL, id, id))objc_msgSend)(
        note, NSSelectorFromString(@"addUserID:forReplicaID:"), userID, writer);
    ((void (*)(id, SEL, id, id))objc_msgSend)(
        note, NSSelectorFromString(@"setNotesVersion:forReplicaID:"), @(version), writer);
}

// A freshly created ICNote has nil creation/modification dates, which Notes
// renders as "January 1, 1". Stamp them so the note has a real timestamp, and
// bump the change count so the sync engine treats it as changed.
static void stampNoteDates(id note, BOOL isNew) {
    if (![note respondsToSelector:@selector(setValue:forKey:)]) {
        return;
    }
    @try {
        NSDate *now = [NSDate date];
        if (isNew) {
            id existing = [note valueForKey:@"creationDate"];
            if (![existing isKindOfClass:[NSDate class]] || [(NSDate *)existing timeIntervalSince1970] < 1.0) {
                [note setValue:now forKey:@"creationDate"];
            }
        }
        [note setValue:now forKey:@"modificationDate"];
        claimSharedNoteWriter(note);
    } @catch (__unused NSException *exception) {
    }
    @try {
        if (NCResponds(note, @selector(updateModificationDateAndChangeCount))) {
            NCInstanceVoid0(note, @selector(updateModificationDateAndChangeCount));
        } else if (NCResponds(note, @selector(updateChangeCountWithReason:))) {
            NCInstanceVoid1(note, @selector(updateChangeCountWithReason:), @"notesctl");
        }
    } @catch (__unused NSException *exception) {
    }
}

// Create a fresh note in the resolved folder with the given title.
static id createNoteWithTitle(NSString *title, NSString *folderRef, NSString *accountRef, id context) {
    id folder = resolvePhysicalDestinationFolder(folderRef, accountRef, context);
    if (!folder) {
        failWithCode(@"invalid_request", @"Could not resolve target folder");
    }
    Class noteClass = NCClass(@"ICNote");
    id note = nil;
    @try {
        note = NCCall1(noteClass, @selector(newNoteWithoutIdentifierInFolder:), folder);
        if (!note) {
            note = NCCall1(noteClass, @selector(newEmptyNoteInFolder:), folder);
        }
    } @catch (NSException *exception) {
        failException(@"Could not create note", exception);
    }
    if (!note) {
        failWithCode(@"internal_error", @"ICNote factory returned nil");
    }
    if (title.length) {
        mutateNoteBody(note, [[NSAttributedString alloc] initWithString:title], NO, NO);
        applyTitleStyleToFirstParagraph(note);
    }
    stampNoteDates(note, YES);
    return note;
}

// For commands that target an existing note (--id) OR create a new one (--title):
// resolve by identifier first, otherwise create a new note titled `title`.
// Defined with relocationRequireSafeNote, after the predicates they use.
static void requireWritableNoteBody(id note);
static void requireUnlockedFetchedNote(id note);

static id resolveOrCreateNote(NSDictionary *cmd, id context) {
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]] ? cmd[@"identifier"] : nil;
    NSString *title = [cmd[@"title"] isKindOfClass:[NSString class]] ? cmd[@"title"] : nil;
    if (identifier.length && title.length) {
        failWithCode(@"invalid_request", @"Specify identifier or title, not both");
    }
    if (identifier.length) {
        id note = resolveNote(identifier, context);
        if (!note) {
            failWithCode(@"invalid_request", @"Note not found");
        }
        requireWritableNoteBody(note);
        return note;
    }
    if (!title.length) {
        failWithCode(@"invalid_request", @"identifier or title is required");
    }
    NSString *folderRef = [cmd[@"folder"] isKindOfClass:[NSString class]] ? cmd[@"folder"] : nil;
    NSString *accountRef = [cmd[@"account"] isKindOfClass:[NSString class]] ? cmd[@"account"] : nil;
    id note = createNoteWithTitle(title, folderRef, accountRef, context);
    if (!noteMatchesFolderAccount(note, folderRef, accountRef, context)) {
        failWithCode(
            @"verification_failed",
            @"New note did not use the requested folder and account"
        );
    }
    return note;
}

// Re-open a saved note in a fresh Core Data context and prove that a creation
// receipt names the exact folder and account selected before the mutation.
static NSDictionary *verifyFreshNoteDestination(
    NSString *identifier,
    NSString *expectedFolderIdentifier,
    NSString *expectedAccountIdentifier
) {
    NSString *verifyPath = nil;
    NSString *verifyError = nil;
    NSManagedObjectContext *verifyContext =
        buildManagedObjectContext(&verifyPath, &verifyError);
    if (!verifyContext) {
        return @{
            @"error": verifyError ?: @"Could not create a fresh verification context",
        };
    }
    id note = resolveNote(identifier, verifyContext);
    if (!note || objectMarkedForDeletion(note)) {
        return @{ @"error": @"Created note did not persist as an active note" };
    }
    id folder = NCInstance0(note, @selector(folder));
    id account = noteAccount(note);
    NSString *folderIdentifier = objectIdentifier(folder);
    NSString *accountIdentifier = objectIdentifier(account);
    if (!folderIdentifier.length ||
        ![folderIdentifier isEqualToString:expectedFolderIdentifier]) {
        return @{ @"error": @"Created note persisted in a different folder" };
    }
    if (!accountIdentifier.length ||
        ![accountIdentifier isEqualToString:expectedAccountIdentifier]) {
        return @{ @"error": @"Created note persisted in a different account" };
    }
    return @{
        @"persisted": @YES,
        @"folderIdentifier": folderIdentifier,
        @"accountIdentifier": accountIdentifier,
    };
}

static id newMergeableAttributedString(void) {
    Class mergeableClass = NCClass(@"ICTTMergeableAttributedString");
    SEL initReplicaSel = @selector(initWithReplicaID:);
    // initWithReplicaID: is an instance method -- must check with
    // instancesRespondToSelector:, not respondsToSelector: on the class object
    // (same pitfall as newChecklistTodo). The class-object check made this
    // function return nil unconditionally.
    if (!mergeableClass || ![mergeableClass instancesRespondToSelector:initReplicaSel]) {
        mergeableClass = NCClass(@"ICTTMergeableString");
    }
    if (!mergeableClass || ![mergeableClass instancesRespondToSelector:initReplicaSel]) {
        return nil;
    }
    NSUUID *replicaID = [[NSUUID alloc] init];
    return ((id (*)(id, SEL, id))objc_msgSend)([mergeableClass alloc], initReplicaSel, replicaID);
}

static id noteMergeableString(id note) {
    if (!note) {
        return nil;
    }
    @try {
        id document = NCInstance0(note, @selector(document));
        if (!document) {
            document = NCInstance0(note, @selector(documentWithoutCreating));
        }
        if (document) {
            id mergeable = NCInstance0(document, @selector(mergeableString));
            if (mergeable) {
                return mergeable;
            }
        }
        return NCInstance0(note, @selector(mergeableString));
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static NSMutableAttributedString *mergeableAttributedStringContent(id mergeable) {
    if (!mergeable) {
        return nil;
    }
    @try {
        // Prefer the committed attributed content. editsAttributedString is a
        // pending-edits buffer that is empty on a freshly loaded note, so reading
        // it first made checklist/append lookups see zero content.
        if (NCResponds(mergeable, @selector(attributedString))) {
            id attributed = NCInstance0(mergeable, @selector(attributedString));
            if ([attributed isKindOfClass:[NSAttributedString class]] && [(NSAttributedString *)attributed length]) {
                return [(NSAttributedString *)attributed mutableCopy];
            }
        }
        if (NCResponds(mergeable, @selector(editsAttributedString))) {
            id edits = NCInstance0(mergeable, @selector(editsAttributedString));
            if ([edits isKindOfClass:[NSAttributedString class]]) {
                return [(NSAttributedString *)edits mutableCopy];
            }
        }
        if (NCResponds(mergeable, @selector(attributedString))) {
            id attributed = NCInstance0(mergeable, @selector(attributedString));
            if ([attributed isKindOfClass:[NSAttributedString class]]) {
                return [(NSAttributedString *)attributed mutableCopy];
            }
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static id newParagraphStyle(NSUInteger styleValue, id todo) {
    Class styleClass = NCClass(@"ICTTMutableParagraphStyle");
    if (!styleClass) {
        return nil;
    }
    id paragraphStyle = nil;
    @try {
        if (NCClassResponds(styleClass, @selector(paragraphStyleNamed:))) {
            paragraphStyle = NCCall1(styleClass, @selector(paragraphStyleNamed:), @"Body");
        }
        if (!paragraphStyle) {
            paragraphStyle = NCAllocInit(styleClass, @selector(init), nil);
        }
        if (paragraphStyle && NCResponds(paragraphStyle, @selector(setStyle:))) {
            NCInstanceVoidUnsignedInt(
                paragraphStyle, @selector(setStyle:), (unsigned int)styleValue);
        }
        if (todo && paragraphStyle && NCResponds(paragraphStyle, @selector(setTodo:))) {
            NCInstanceVoid1(paragraphStyle, @selector(setTodo:), todo);
        }
    } @catch (__unused NSException *exception) {
        return nil;
    }
    return paragraphStyle;
}

static NSUInteger paragraphStyleValue(id paragraphStyle) {
    if (!paragraphStyle) {
        return kTTStyleBody;
    }
    @try {
        if (NCResponds(paragraphStyle, @selector(style))) {
            return (NSUInteger)NCInstanceUnsignedInt0(paragraphStyle, @selector(style));
        }
    } @catch (__unused NSException *exception) {
    }
    return kTTStyleBody;
}

// Read a paragraph's own style, whatever the paragraph is made of.
//
// Reading the attribute at the paragraph's first character is wrong for the
// row this selector exists to serve: a paragraph whose only content is an
// attachment token carries the attachment's attributes there and no paragraph
// style at all, so a chip-headed subheading answered "body" and went uncounted.
// A paragraph's style rides on its *terminator* -- the invariant this file
// already enforces when writing (extendParagraphStylesOverTerminators) -- so
// the terminator is read first, and a paragraph without one (the last in the
// note) falls back to the first styled character it does have.
static id editParagraphStyleForRange(
    NSAttributedString *snapshot,
    NSRange paragraphRange,
    NSRange enclosingRange
) {
    NSUInteger terminator = NSMaxRange(paragraphRange);
    if (terminator < NSMaxRange(enclosingRange) && terminator < snapshot.length) {
        id style = [snapshot attribute:kTTStyleAttribute
                               atIndex:terminator
                        effectiveRange:NULL];
        if (style) {
            return style;
        }
    }
    NSRange scan = NSIntersectionRange(enclosingRange, NSMakeRange(0, snapshot.length));
    if (!scan.length) {
        return nil;
    }
    __block id found = nil;
    [snapshot enumerateAttribute:kTTStyleAttribute
                         inRange:scan
                         options:0
                      usingBlock:^(id value, __unused NSRange effectiveRange, BOOL *stop) {
        if (value) {
            found = value;
            *stop = YES;
        }
    }];
    return found;
}

// The style of a body's unterminated last paragraph, read terminator-first
// like every other paragraph, for writers that must close it before
// appending after it.
static id editOpenLastParagraphStyle(NSAttributedString *content) {
    if (!content.length) {
        return nil;
    }
    NSRange lastParagraph = [content.string paragraphRangeForRange:NSMakeRange(content.length - 1, 0)];
    return editParagraphStyleForRange(content, lastParagraph, lastParagraph);
}

// The break that closes a body's open last paragraph before something is
// appended on a new line: nothing when the body is empty or already ends in
// a break, otherwise "\n" carrying that paragraph's own style. Notes styles
// every terminator, so a bare "\n" would drop a quote level or list style.
static NSAttributedString *paragraphBreakClosingBody(NSAttributedString *content) {
    if (!content.length || [content.string characterAtIndex:content.length - 1] == '\n') {
        return [[NSAttributedString alloc] init];
    }
    id style = editOpenLastParagraphStyle(content);
    return [[NSAttributedString alloc] initWithString:@"\n"
                                           attributes:style ? @{ kTTStyleAttribute: style } : @{}];
}

static id newChecklistTodo(BOOL done) {
    Class todoClass = NCClass(@"ICTTTodo");
    // initWithIdentifier:done: is an instance method — must check with
    // instancesRespondToSelector:, not respondsToSelector: on the class object.
    if (!todoClass || ![todoClass instancesRespondToSelector:@selector(initWithIdentifier:done:)]) {
        return nil;
    }
    NSUUID *identifier = [[NSUUID alloc] init];
    return ((id (*)(id, SEL, id, BOOL))objc_msgSend)([todoClass alloc], @selector(initWithIdentifier:done:), identifier, done);
}

static id copyChecklistTodoWithDone(id todo, BOOL done) {
    if (!todo) {
        return newChecklistTodo(done);
    }
    @try {
        NSUUID *identifier = NCInstance0(todo, @selector(uuid));
        if (![identifier isKindOfClass:[NSUUID class]]) {
            identifier = [[NSUUID alloc] init];
        }
        Class todoClass = NCClass(@"ICTTTodo");
        if (todoClass && [todoClass instancesRespondToSelector:@selector(initWithIdentifier:done:)]) {
            return ((id (*)(id, SEL, id, BOOL))objc_msgSend)([todoClass alloc], @selector(initWithIdentifier:done:), identifier, done);
        }
        if (NCResponds(todo, @selector(todoWithDone:))) {
            // todoWithDone: takes a plain BOOL — never box it into an id slot.
            return ((id (*)(id, SEL, BOOL))objc_msgSend)(todo, @selector(todoWithDone:), done);
        }
    } @catch (__unused NSException *exception) {
    }
    return newChecklistTodo(done);
}

static NSArray<NSPresentationIntent *> *markdownPresentationIntents(id value) {
    NSMutableArray<NSPresentationIntent *> *intents = [NSMutableArray array];
    NSMutableSet<NSNumber *> *identities = [NSMutableSet set];
    NSArray *candidates = [value isKindOfClass:[NSArray class]]
        ? value
        : (value ? @[value] : @[]);
    for (id candidate in candidates) {
        NSPresentationIntent *cursor =
            [candidate isKindOfClass:[NSPresentationIntent class]]
                ? candidate
                : nil;
        while (cursor) {
            NSNumber *identity = @(cursor.identity);
            if (![identities containsObject:identity]) {
                [identities addObject:identity];
                [intents addObject:cursor];
            }
            cursor = cursor.parentIntent;
        }
    }
    return intents;
}

static BOOL markdownIntentsContainKind(
    NSArray<NSPresentationIntent *> *intents,
    NSPresentationIntentKind kind
) {
    for (NSPresentationIntent *intent in intents) {
        if (intent.intentKind == kind) {
            return YES;
        }
    }
    return NO;
}

// Lists around a paragraph, innermost first.
static NSArray<NSPresentationIntent *> *markdownListIntents(NSArray<NSPresentationIntent *> *intents) {
    return [intents filteredArrayUsingPredicate:[NSPredicate predicateWithBlock:
        ^BOOL(NSPresentationIntent *intent, __unused NSDictionary *bindings) {
            return intent.intentKind == NSPresentationIntentKindUnorderedList ||
                intent.intentKind == NSPresentationIntentKindOrderedList;
        }]];
}

static NSUInteger markdownBlockStyleForIntents(
    NSArray<NSPresentationIntent *> *intents,
    BOOL isTask
) {
    for (NSPresentationIntent *intent in intents) {
        if (intent.intentKind == NSPresentationIntentKindHeader) {
            // Exact inverse of the Markdown export (title -> #, heading -> ##,
            // subheading -> ###) and the same shape the public HTML path gives
            // Notes (<h1>/<h2>/<h3>). A body H1 keeps the Title style; it still
            // sits below the native title because creation splices after it.
            if (intent.headerLevel <= 1) {
                return kTTStyleTitle;
            }
            return intent.headerLevel == 2 ? kTTStyleHeading : kTTStyleSubheading;
        }
    }
    if (markdownIntentsContainKind(intents, NSPresentationIntentKindCodeBlock)) {
        return kTTStyleMonospaced;
    }
    NSPresentationIntent *list = markdownListIntents(intents).firstObject;
    if (!list) {
        return kTTStyleBody;
    }
    if (list.intentKind == NSPresentationIntentKindOrderedList) {
        return kTTStyleNumbered;
    }
    return isTask ? kTTStyleChecklist : kTTStyleBulleted;
}

// Foundation removes Markdown list delimiters but leaves task markers as the
// literal prefix "[ ]" / "[x]". Recognize them only inside an unordered-list
// presentation intent and remove the marker before the text reaches Notes.
static BOOL markdownTaskMarker(
    NSString *text,
    BOOL *doneOut,
    NSUInteger *consumedOut
) {
    if (text.length < 3 || [text characterAtIndex:0] != '[' ||
        [text characterAtIndex:2] != ']') {
        return NO;
    }
    unichar state = [text characterAtIndex:1];
    if (state != ' ' && state != 'x' && state != 'X') {
        return NO;
    }
    if (text.length > 3 &&
        ![[NSCharacterSet whitespaceCharacterSet]
            characterIsMember:[text characterAtIndex:3]]) {
        return NO;
    }
    NSUInteger consumed = 3;
    while (consumed < text.length &&
           [[NSCharacterSet whitespaceCharacterSet]
               characterIsMember:[text characterAtIndex:consumed]]) {
        consumed += 1;
    }
    if (doneOut) {
        *doneOut = state == 'x' || state == 'X';
    }
    if (consumedOut) {
        *consumedOut = consumed;
    }
    return YES;
}

// Give the text between each pair of marks its attribute, and remove the marks.
// Marks are ranges of `string`, in order. A pair is two indexes into them.
static void markdownReplaceMarks(NSMutableAttributedString *string, NSArray<NSValue *> *marks,
                                 NSArray<NSArray *> *pairs) {
    NSMutableIndexSet *used = [NSMutableIndexSet indexSet];
    for (NSArray *pair in pairs) {
        NSUInteger start = NSMaxRange(marks[[pair[0] unsignedIntegerValue]].rangeValue);
        NSUInteger end = marks[[pair[1] unsignedIntegerValue]].rangeValue.location;
        [string addAttributes:pair[2] range:NSMakeRange(start, end - start)];
        [used addIndex:[pair[0] unsignedIntegerValue]];
        [used addIndex:[pair[1] unsignedIntegerValue]];
    }
    NSMutableAttributedString *kept = [[NSMutableAttributedString alloc] init];
    __block NSUInteger position = 0;
    [used enumerateIndexesUsingBlock:^(NSUInteger index, __unused BOOL *stop) {
        NSRange mark = marks[index].rangeValue;
        [kept appendAttributedString:[string attributedSubstringFromRange:NSMakeRange(position, mark.location - position)]];
        position = NSMaxRange(mark);
    }];
    if (used.count) {
        [kept appendAttributedString:[string attributedSubstringFromRange:NSMakeRange(position, string.length - position)]];
        [string setAttributedString:kept];
    }
}

static BOOL markdownIsPunctuation(unichar character) {
    return [[NSCharacterSet punctuationCharacterSet] characterIsMember:character] ||
        [@"$+<=>^`|~" rangeOfString:[NSString stringWithCharacters:&character length:1]].location != NSNotFound;
}

// The parser drops the backslash of an escaped character, so "\=\=" would read as a
// mark. These two stand in for an escaped "=" and "<" until the marks are read. The
// parser must see punctuation, so they are punctuation no note is written with.
static NSString * const kMarkdownEscapedEquals = @"\u1CC6";
static NSString * const kMarkdownEscapedLess = @"\u1CC7";

// Put the stand-ins in for the escapes that touch an extra mark. An escaped
// backslash is matched only to step over it.
static NSString *markdownHoldEscapes(NSString *markdown) {
    if ([markdown containsString:kMarkdownEscapedEquals] || [markdown containsString:kMarkdownEscapedLess]) {
        return markdown;
    }
    NSRegularExpression *escapes = [NSRegularExpression regularExpressionWithPattern:
        @"\\\\\\\\|(\\\\=(?==|\\\\=)|(?<==)\\\\=)|(\\\\<(?=/?(?:u|sup|sub|mark)>))" options:0 error:NULL];
    NSMutableString *held = nil;
    for (NSTextCheckingResult *match in
         [escapes matchesInString:markdown options:0 range:NSMakeRange(0, markdown.length)].reverseObjectEnumerator) {
        if (![match rangeAtIndex:1].length && ![match rangeAtIndex:2].length) {
            continue;
        }
        held = held ?: [markdown mutableCopy];
        [held replaceCharactersInRange:match.range
                            withString:[match rangeAtIndex:1].length ? kMarkdownEscapedEquals : kMarkdownEscapedLess];
    }
    return held ?: markdown;
}

// Put back what the stand-ins hold. In code a backslash is text, so it returns too.
// In an address the parser wrote them percent-encoded.
static void markdownReleaseEscapes(NSMutableAttributedString *string, BOOL isCodeBlock) {
    for (NSAttributedStringKey key in @[NSLinkAttributeName, NSImageURLAttributeName]) {
        [string enumerateAttribute:key inRange:NSMakeRange(0, string.length) options:0
                        usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
            NSString *address = [value isKindOfClass:[NSURL class]] ? [value absoluteString] : nil;
            NSString *released = [[address stringByReplacingOccurrencesOfString:@"%E1%B3%86" withString:@"="]
                stringByReplacingOccurrencesOfString:@"%E1%B3%87" withString:@"%3C"];
            NSURL *url = [released isEqualToString:address] ? nil : [NSURL URLWithString:released];
            if (url) {
                [string addAttribute:key value:url range:range];
            }
        }];
    }
    NSRegularExpression *held = [NSRegularExpression regularExpressionWithPattern:
        [NSString stringWithFormat:@"[%@%@]", kMarkdownEscapedEquals, kMarkdownEscapedLess] options:0 error:NULL];
    for (NSTextCheckingResult *match in
         [held matchesInString:string.string options:0 range:NSMakeRange(0, string.length)].reverseObjectEnumerator) {
        NSNumber *intent = [string attribute:NSInlinePresentationIntentAttributeName atIndex:match.range.location effectiveRange:NULL];
        BOOL isCode = isCodeBlock || (intent.unsignedIntegerValue & NSInlinePresentationIntentCode);
        BOOL isEquals = [[string.string substringWithRange:match.range] isEqualToString:kMarkdownEscapedEquals];
        [string replaceCharactersInRange:match.range withString:isEquals ? (isCode ? @"\\=" : @"=") : (isCode ? @"\\<" : @"<")];
    }
}

// Read the marks Markdown export writes for what Markdown has no syntax for:
// <u>, <sup>, <sub>, ==highlight==, and <mark>, its form where "==" could be code.
// The mark has no color, so a highlight gets Notes' first one, purple. Marks in code, and marks with no pair, stay text.
static void markdownApplyExtraMarks(NSMutableAttributedString *string) {
    BOOL (^isCode)(NSUInteger) = ^BOOL(NSUInteger index) {
        NSNumber *intent = [string attribute:NSInlinePresentationIntentAttributeName atIndex:index effectiveRange:NULL];
        return (intent.unsignedIntegerValue & NSInlinePresentationIntentCode) != 0;
    };
    NSUInteger (^formatOf)(NSUInteger) = ^NSUInteger(NSUInteger index) {
        NSDictionary *attributes = [string attributesAtIndex:index effectiveRange:NULL];
        return [attributes[NSInlinePresentationIntentAttributeName] unsignedIntegerValue] << 4 |
            ([attributes[kTTSuperscriptAttribute] unsignedIntegerValue] & 3) << 2 |
            (attributes[kTTUnderlineAttribute] ? 2 : 0) | (attributes[NSLinkAttributeName] ? 1 : 0);
    };
    if ([string.string containsString:@"</"]) {
        NSDictionary<NSString *, NSDictionary *> *formats = @{
            @"u": @{ kTTUnderlineAttribute: @YES },
            @"sup": @{ kTTSuperscriptAttribute: @1 },
            @"sub": @{ kTTSuperscriptAttribute: @(-1) },
            @"mark": @{ kTTEmphasisAttribute: @1 },
        };
        NSRegularExpression *tags = [NSRegularExpression regularExpressionWithPattern:@"<(/?)(u|sup|sub|mark)>" options:0 error:NULL];
        NSMutableArray<NSValue *> *marks = [NSMutableArray array];
        NSMutableArray<NSArray *> *pairs = [NSMutableArray array];
        NSMutableDictionary<NSString *, NSNumber *> *open = [NSMutableDictionary dictionary];
        for (NSTextCheckingResult *match in [tags matchesInString:string.string options:0 range:NSMakeRange(0, string.length)]) {
            NSUInteger at = match.range.location;
            // The parser marks a tag as HTML, except inside a link's text. A tag
            // it did not mark was escaped, so it is text.
            NSNumber *intent = [string attribute:NSInlinePresentationIntentAttributeName atIndex:at effectiveRange:NULL];
            BOOL isTag = (intent.unsignedIntegerValue & NSInlinePresentationIntentInlineHTML) ||
                [string attribute:NSLinkAttributeName atIndex:at effectiveRange:NULL];
            if (!isTag || isCode(at)) {
                continue;
            }
            NSString *name = [string.string substringWithRange:[match rangeAtIndex:2]];
            [marks addObject:[NSValue valueWithRange:match.range]];
            if (![match rangeAtIndex:1].length) {
                open[name] = @(marks.count - 1);
            } else if (open[name]) {
                if (at > NSMaxRange(marks[open[name].unsignedIntegerValue].rangeValue)) {
                    [pairs addObject:@[open[name], @(marks.count - 1), formats[name]]];
                }
                [open removeObjectForKey:name];
            }
        }
        markdownReplaceMarks(string, marks, pairs);
    }
    if (![string.string containsString:@"=="]) {
        return;
    }
    NSString *text = string.string;
    NSCharacterSet *spaces = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    NSMutableCharacterSet *spacesAndOperators = [spaces mutableCopy];
    [spacesAndOperators addCharactersInString:@"&|,;?()"];
    NSCharacterSet *valueStarts = [NSCharacterSet characterSetWithCharactersInString:@"\"'-([{$@\u201C\u2018"];
    NSRegularExpression *equals = [NSRegularExpression regularExpressionWithPattern:@"=+" options:0 error:NULL];
    NSMutableArray<NSValue *> *marks = [NSMutableArray array];
    NSMutableArray<NSArray *> *pairs = [NSMutableArray array];
    __block NSNumber *open = nil;
    __block BOOL openInWord = NO;
    // Look inside one format at a time: "==a==**==b==**" reads "==a====b==" here.
    [string enumerateAttributesInRange:NSMakeRange(0, text.length) options:0
                            usingBlock:^(__unused NSDictionary *attributes, NSRange range, __unused BOOL *stop) {
        if (isCode(range.location)) {
            return;
        }
        for (NSTextCheckingResult *match in [equals matchesInString:text options:0 range:range]) {
            if (match.range.length != 2) {
                continue;
            }
            // CommonMark's rule for emphasis: a mark opens before a word and
            // closes after one, so "a == b" and "YWI==, YWM==" stay text. So does code
            // such as "a==1&&b==2": two marks inside words pair only around part of a
            // word, with no space or operator, and a mark before a quote or bracket
            // ("b=='x'") counts as inside.
            unichar before = match.range.location ? [text characterAtIndex:match.range.location - 1] : ' ';
            unichar after = NSMaxRange(match.range) < text.length ? [text characterAtIndex:NSMaxRange(match.range)] : ' ';
            BOOL spaceBefore = [spaces characterIsMember:before], spaceAfter = [spaces characterIsMember:after];
            BOOL markBefore = markdownIsPunctuation(before), markAfter = markdownIsPunctuation(after);
            // The parser took its own marks out. In "==**a**==b" and "==(a)==**b**" one
            // stood where the format changes: inside the word, or as punctuation after it.
            BOOL changesBefore = match.range.location && formatOf(match.range.location - 1) != formatOf(match.range.location);
            BOOL changesAfter = NSMaxRange(match.range) < text.length &&
                formatOf(NSMaxRange(match.range)) != formatOf(match.range.location);
            BOOL opens = !spaceAfter && (!markAfter || changesAfter || spaceBefore || markBefore || changesBefore);
            BOOL closes = !spaceBefore && (!markBefore || changesBefore || spaceAfter || markAfter || changesAfter);
            BOOL inWord = !spaceBefore && !spaceAfter && !markBefore && !changesBefore && !changesAfter &&
                (!markAfter || [valueStarts characterIsMember:after]);
            [marks addObject:[NSValue valueWithRange:match.range]];
            if (open && closes && inWord && openInWord) {
                NSUInteger start = NSMaxRange(marks[open.unsignedIntegerValue].rangeValue);
                NSRange between = NSMakeRange(start, match.range.location - start);
                closes = [text rangeOfCharacterFromSet:spacesAndOperators options:0 range:between].location == NSNotFound;
            }
            if (open && closes) {
                [pairs addObject:@[open, @(marks.count - 1), @{ kTTEmphasisAttribute: @1 }]];
                open = nil;
            } else if (opens) {
                open = @(marks.count - 1);
                openInWord = inWord;
            }
        }
    }];
    markdownReplaceMarks(string, marks, pairs);
}

static void applyInlineTTAttributes(NSMutableAttributedString *string, NSRange range) {
    [string enumerateAttributesInRange:range options:0 usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attrs, NSRange subRange, __unused BOOL *stop) {
        NSMutableDictionary *replacement = [NSMutableDictionary dictionary];
        NSUInteger hints = 0;

        if (@available(macOS 12.0, *)) {
            NSNumber *inlineIntentValue = attrs[NSInlinePresentationIntentAttributeName];
            if ([inlineIntentValue isKindOfClass:[NSNumber class]]) {
                NSInlinePresentationIntent inlineIntent = inlineIntentValue.unsignedIntegerValue;
                if (inlineIntent & NSInlinePresentationIntentStronglyEmphasized) {
                    hints |= kTTHintsBold;
                }
                if (inlineIntent & NSInlinePresentationIntentEmphasized) {
                    hints |= kTTHintsItalic;
                }
                if (inlineIntent & NSInlinePresentationIntentStrikethrough) {
                    replacement[kTTStrikethroughAttribute] = @YES;
                }
            }
        }

        NSFont *font = attrs[NSFontAttributeName];
        if ([font isKindOfClass:[NSFont class]]) {
            NSFontDescriptor *descriptor = font.fontDescriptor;
            NSDictionary *traits = [descriptor objectForKey:NSFontTraitsAttribute];
            if ([[traits objectForKey:NSFontWeightTrait] doubleValue] >= NSFontWeightSemibold) {
                hints |= kTTHintsBold;
            }
            NSNumber *symbolicTraits = [traits objectForKey:NSFontSymbolicTrait];
            if (symbolicTraits && (symbolicTraits.unsignedIntValue & NSFontItalicTrait)) {
                hints |= kTTHintsItalic;
            }
        }

        if (hints) {
            replacement[kTTHintsAttribute] = @(hints);
        }

        NSNumber *underline = attrs[NSUnderlineStyleAttributeName];
        if (underline && underline.integerValue != NSUnderlineStyleNone) {
            replacement[kTTUnderlineAttribute] = @YES;
        }

        NSNumber *strikethrough = attrs[NSStrikethroughStyleAttributeName];
        if (strikethrough && strikethrough.integerValue != NSUnderlineStyleNone) {
            replacement[kTTStrikethroughAttribute] = @YES;
        }

        // An image becomes a link to its address, as in the public importer.
        NSURL *link = NCAllowedParsedLink(attrs[NSLinkAttributeName] ?: attrs[NSImageURLAttributeName]);
        if (link) {
            replacement[NSLinkAttributeName] = link;
        }

        if (replacement.count) {
            [string addAttributes:replacement range:subRange];
        }
    }];
}

// Keep only the text attributes Notes stores. The parser's own keys (presentation
// intents, list delimiters, source positions, image URLs, languages) do not
// survive a save, so a body digest that included them could never match.
static NSAttributedString *markdownStoredText(NSAttributedString *text) {
    NSArray<NSAttributedStringKey> *storedKeys = @[
        kTTStyleAttribute, kTTHintsAttribute, kTTUnderlineAttribute, kTTStrikethroughAttribute,
        kTTEmphasisAttribute, kTTSuperscriptAttribute, NSLinkAttributeName];
    NSMutableAttributedString *stored = [[NSMutableAttributedString alloc] initWithString:text.string];
    [text enumerateAttributesInRange:NSMakeRange(0, text.length)
                             options:0
                          usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attrs, NSRange range, __unused BOOL *stop) {
        NSMutableDictionary *kept = [[attrs dictionaryWithValuesForKeys:storedKeys] mutableCopy];
        kept[NSLinkAttributeName] = NCAllowedParsedLink(attrs[NSLinkAttributeName]);
        [kept removeObjectsForKeys:[kept allKeysForObject:[NSNull null]]];
        [stored setAttributes:kept range:range];
    }];
    return stored;
}

// The first and last source line of parsed Markdown text, or zeros where the
// parser gives none (a divider).
static void markdownSourceLines(NSAttributedString *text, NSInteger *firstOut, NSInteger *lastOut) {
    [text enumerateAttribute:NSMarkdownSourcePositionAttributeName inRange:NSMakeRange(0, text.length) options:0
                  usingBlock:^(NSAttributedStringMarkdownSourcePosition *position, __unused NSRange range, __unused BOOL *stop) {
        if (position.startLine > 0) {
            *firstOut = *firstOut ?: position.startLine;
            *lastOut = MAX(*lastOut, position.endLine);
        }
    }];
}

// One source line, counted from 1, without spaces or quote marks.
static NSString *markdownBareLine(NSArray<NSString *> *lines, NSUInteger line) {
    NSCharacterSet *marks = [NSCharacterSet characterSetWithCharactersInString:@"> \t"];
    return [[lines[line - 1] componentsSeparatedByCharactersInSet:marks] componentsJoinedByString:@""];
}

static BOOL markdownLineIsDivider(NSArray<NSString *> *lines, NSUInteger line) {
    NSString *bare = markdownBareLine(lines, line);
    return bare.length >= 3 && [@"-*_" containsString:[bare substringToIndex:1]] &&
        ![bare stringByReplacingOccurrencesOfString:[bare substringToIndex:1] withString:@""].length;
}

// Corrects the lines the parser gives for each block: it gives a divider none,
// and counts the blank lines after indented code as part of it.
static void markdownPlaceBlocks(NSArray<NSMutableDictionary *> *blocks, NSArray<NSString *> *lines) {
    NSUInteger last = 0;
    for (NSMutableDictionary *block in blocks) {
        NSUInteger first = [block[@"firstLine"] unsignedIntegerValue];
        if (first) {
            last = MIN([block[@"lastLine"] unsignedIntegerValue], lines.count);
            while (last > first && ![lines[last - 1] stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet].length) {
                last--;
            }
        } else {
            first = last + 1;
            for (NSUInteger line = first; line <= lines.count; line++) {
                if (markdownLineIsDivider(lines, line)) {
                    first = line;
                    break;
                }
            }
            last = first;
        }
        block[@"firstLine"] = @(first);
        block[@"lastLine"] = @(last);
    }
}

// Notes adds no space around paragraphs, so every blank line above a block stays.
// Only those inside a list go, because they would restart its numbering. `above`
// is nil for the first block.
static NSUInteger markdownBlankLines(NSArray<NSString *> *lines, NSDictionary *above, NSDictionary *block) {
    NSPresentationIntent *list = markdownListIntents(block[@"intents"]).lastObject;
    if (list && markdownListIntents(above[@"intents"]).lastObject.identity == list.identity) {
        return 0;
    }
    NSUInteger blank = 0;
    for (NSUInteger line = [above[@"lastLine"] unsignedIntegerValue] + 1; line < [block[@"firstLine"] unsignedIntegerValue]; line++) {
        blank += !markdownBareLine(lines, line).length;
    }
    return blank;
}

static NSString * const kMarkdownAlignmentWarning = @"Table column alignment was not kept.";

// Add one table cell's text to the grid being collected for its table.
static void markdownCollectTableCell(
    NSMutableArray<NSMutableArray<NSMutableAttributedString *> *> *rows,
    NSArray<NSPresentationIntent *> *intents,
    NSInteger columnCount,
    NSAttributedString *text
) {
    NSInteger row = 0, column = 0;
    for (NSPresentationIntent *intent in intents) {
        if (intent.intentKind == NSPresentationIntentKindTableCell) {
            column = intent.column;
        } else if (intent.intentKind == NSPresentationIntentKindTableRow) {
            row = intent.row;
        }
    }
    // Empty cells produce no text, so fill the grid up to this one.
    while ((NSInteger)rows.count <= row) {
        NSMutableArray *cells = [NSMutableArray array];
        while ((NSInteger)cells.count < columnCount) {
            [cells addObject:[[NSMutableAttributedString alloc] init]];
        }
        [rows addObject:cells];
    }
    if (column < columnCount) {
        [rows[row][column] appendAttributedString:text];
    }
}

// The parser drops the formatting inside a link's text: "[**New** post](url)"
// comes back plain. Read each such text again by itself, and put its formats back.
static void markdownFormatLinkText(NSMutableAttributedString *parsed, NSArray<NSString *> *lines) {
    NSData *line = nil;
    NSInteger lineNumber = 0;
    NSAttributedStringMarkdownParsingOptions *options = [[NSAttributedStringMarkdownParsingOptions alloc] init];
    options.interpretedSyntax = NSAttributedStringMarkdownInterpretedSyntaxInlineOnlyPreservingWhitespace;
    for (NSUInteger index = 0; index < parsed.length;) {
        NSRange range;
        NSDictionary<NSAttributedStringKey, id> *attributes = [parsed attributesAtIndex:index effectiveRange:&range];
        index = NSMaxRange(range);
        NSAttributedStringMarkdownSourcePosition *position = attributes[NSMarkdownSourcePositionAttributeName];
        if (!attributes[NSLinkAttributeName] || position.startLine < 1 || position.startLine != position.endLine) {
            continue;
        }
        if ((NSUInteger)position.startLine > lines.count) {
            continue;
        }
        // Columns count UTF-8 bytes, from 1.
        if (lineNumber != position.startLine) {
            lineNumber = position.startLine;
            line = [lines[lineNumber - 1] dataUsingEncoding:NSUTF8StringEncoding];
        }
        if (position.startColumn < 1 || position.endColumn < position.startColumn || (NSUInteger)position.endColumn > line.length) {
            continue;
        }
        NSData *bytes = [line subdataWithRange:NSMakeRange(position.startColumn - 1, position.endColumn - position.startColumn + 1)];
        NSString *source = [[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
        NSString *text = [parsed.string substringWithRange:range];
        if (!source || [source isEqualToString:text]) {
            continue;
        }
        NSAttributedString *label = [[NSAttributedString alloc] initWithMarkdownString:source options:options baseURL:nil error:NULL];
        if (![label.string isEqualToString:text]) {
            continue;
        }
        NSUInteger outer = [attributes[NSInlinePresentationIntentAttributeName] unsignedIntegerValue];
        [label enumerateAttribute:NSInlinePresentationIntentAttributeName inRange:NSMakeRange(0, label.length) options:0
                       usingBlock:^(NSNumber *intent, NSRange part, __unused BOOL *stop) {
            if (intent) {
                [parsed addAttribute:NSInlinePresentationIntentAttributeName value:@(outer | intent.unsignedIntegerValue)
                               range:NSMakeRange(range.location + part.location, part.length)];
            }
        }];
    }
}

// What a plain newline inside a paragraph becomes, by `lineBreaks` value.
// Nil for a value that names none of them.
static NSString *markdownPlainBreak(id choice) {
    if (choice == nil) {
        return @" ";
    }
    return [choice isKindOfClass:[NSString class]]
        ? @{ @"space": @" ", @"soft": @"\u2028", @"paragraph": @"\n" }[choice] : nil;
}

// Give each line break the parser found in a paragraph its Notes character. A
// hard break (two spaces or a backslash) is always U+2028, Notes' Shift-Return.
static void markdownApplyLineBreaks(NSMutableAttributedString *content, NSString *plainBreak) {
    NSMutableIndexSet *hard = [NSMutableIndexSet indexSet], *plain = [NSMutableIndexSet indexSet];
    [content enumerateAttribute:NSInlinePresentationIntentAttributeName inRange:NSMakeRange(0, content.length) options:0
                     usingBlock:^(NSNumber *intent, NSRange range, __unused BOOL *stop) {
        if (intent.unsignedIntegerValue & NSInlinePresentationIntentLineBreak) {
            [hard addIndexesInRange:range];
        } else if (intent.unsignedIntegerValue & NSInlinePresentationIntentSoftBreak) {
            [plain addIndexesInRange:range];
        }
    }];
    void (^replace)(NSMutableIndexSet *, NSString *) = ^(NSMutableIndexSet *breaks, NSString *mark) {
        [breaks enumerateRangesUsingBlock:^(NSRange range, __unused BOOL *stop) {
            [content.mutableString replaceCharactersInRange:range
                withString:[@"" stringByPaddingToLength:range.length withString:mark startingAtIndex:0]];
            if ([mark isEqualToString:@"\n"]) {
                // The end of a paragraph carries no formatting of the text around it.
                [content setAttributes:@{} range:range];
            }
        }];
    };
    replace(hard, @"\u2028");
    replace(plain, plainBreak);
}

// Parse Markdown into Notes' own text. Tables become native attachments of `note`.
// `plainBreak` joins the lines of a paragraph outside lists.
static NSAttributedString *attributedStringFromMarkdown(
    NSString *markdown, NSString *plainBreak, id note, NSMutableArray<NSString *> *warnings
) {
    if (![markdown isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"markdown must be a string");
    }
    if (![NSAttributedString instancesRespondToSelector:@selector(initWithMarkdownString:options:baseURL:error:)]) {
        failWithCode(@"internal_error", @"NSAttributedString markdown parsing is unavailable on this macOS version");
    }
    // Foundation returns nil, with no error, for empty input. Importing a
    // document whose only line was the title's own heading leaves exactly that.
    if (markdown.length == 0) {
        return [[NSAttributedString alloc] init];
    }
    NSString *source = markdown;
    markdown = markdownHoldEscapes(source);
    BOOL holdsEscapes = markdown != source;

    NSError *error = nil;
    NSAttributedStringMarkdownParsingOptions *options = [[NSAttributedStringMarkdownParsingOptions alloc] init];
    options.interpretedSyntax = NSAttributedStringMarkdownInterpretedSyntaxFull;
    options.appliesSourcePositionAttributes = YES;
    NSMutableAttributedString *parsed = [[NSMutableAttributedString alloc] initWithMarkdownString:markdown options:options baseURL:nil error:&error];
    if (!parsed) {
        failWithCode(@"invalid_request", error.localizedDescription ?: @"Could not parse markdown");
    }
    NSArray<NSString *> *lines = [[[markdown stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"]
        stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"] componentsSeparatedByString:@"\n"];
    markdownFormatLinkText(parsed, lines);

    // Foundation deliberately omits separators between Markdown presentation
    // blocks. Its plain string is therefore "HeadingBodyitem oneitem two" even
    // though NSPresentationIntent still identifies every semantic paragraph.
    // Rebuild those boundaries before applying Notes paragraph styles.
    NSMutableArray<NSMutableDictionary *> *blocks = [NSMutableArray array];
    [parsed enumerateAttribute:NSPresentationIntentAttributeName
                       inRange:NSMakeRange(0, parsed.length)
                       options:0
                    usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
        if (range.length == 0) {
            return;
        }
        NSArray<NSPresentationIntent *> *intents =
            markdownPresentationIntents(value);
        NSInteger firstLine = 0, lastLine = 0;
        markdownSourceLines([parsed attributedSubstringFromRange:range], &firstLine, &lastLine);
        for (NSPresentationIntent *table in intents) {
            if (table.intentKind != NSPresentationIntentKindTable) {
                continue;
            }
            NSString *tableIdentity = [NSString stringWithFormat:@"table:%ld", (long)table.identity];
            if (![blocks.lastObject[@"identity"] isEqualToString:tableIdentity]) {
                [blocks addObject:[@{ @"identity": tableIdentity, @"rows": [NSMutableArray array],
                                      @"firstLine": @(firstLine) } mutableCopy]];
                for (NSNumber *alignment in table.columnAlignments) {
                    if (alignment.integerValue != NSPresentationIntentTableColumnAlignmentLeft &&
                        ![warnings containsObject:kMarkdownAlignmentWarning]) {
                        [warnings addObject:kMarkdownAlignmentWarning];
                    }
                }
            }
            blocks.lastObject[@"lastLine"] = @(MAX(lastLine, [blocks.lastObject[@"lastLine"] integerValue]));
            markdownCollectTableCell(blocks.lastObject[@"rows"], intents, table.columnCount,
                [parsed attributedSubstringFromRange:range]);
            return;
        }
        NSPresentationIntent *leaf = intents.firstObject;
        NSString *identity = leaf
            ? [NSString stringWithFormat:@"intent:%ld", (long)leaf.identity]
            : [NSString stringWithFormat:@"range:%lu", (unsigned long)range.location];
        NSMutableDictionary *last = blocks.lastObject;
        NSMutableAttributedString *content = last[@"content"];
        if (last && [last[@"identity"] isEqualToString:identity]) {
            [content appendAttributedString:
                [parsed attributedSubstringFromRange:range]];
            last[@"lastLine"] = @(MAX(lastLine, [last[@"lastLine"] integerValue]));
            return;
        }
        [blocks addObject:[@{
            @"identity": identity,
            @"intents": intents,
            @"firstLine": @(firstLine),
            @"lastLine": @(lastLine),
            @"content": [[parsed attributedSubstringFromRange:range] mutableCopy],
        } mutableCopy]];
    }];

    // These two texts are the same in notesctl/markdown_html.py.
    [parsed enumerateAttribute:NSImageURLAttributeName inRange:NSMakeRange(0, parsed.length) options:0
                    usingBlock:^(id value, __unused NSRange range, BOOL *stop) {
        if (value) {
            [warnings addObject:@"Images were not imported; each became its description, linked if the address allows it."];
            *stop = YES;
        }
    }];
    NSMutableAttributedString *rebuilt = [[NSMutableAttributedString alloc] init];
    __block id previousParagraphStyle = nil;
    __block NSDictionary *above = nil;
    NSMutableSet<NSNumber *> *numberedLists = [NSMutableSet set];
    markdownPlaceBlocks(blocks, lines);
    // Ends the paragraph above `block`, and adds the blank lines between them.
    void (^startParagraph)(NSDictionary *) = ^(NSDictionary *block) {
        if (above) {
            [rebuilt appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"
                attributes:previousParagraphStyle ? @{ kTTStyleAttribute: previousParagraphStyle } : @{}]];
        }
        for (NSUInteger count = markdownBlankLines(lines, above, block); count > 0; count--) {
            id blank = newParagraphStyle(kTTStyleBody, nil);
            NSPresentationIntent *quoteAbove = [above[@"intents"] lastObject], *quote = [block[@"intents"] lastObject];
            if (quote.intentKind == NSPresentationIntentKindBlockQuote && quote.identity == quoteAbove.identity &&
                NCResponds(blank, @selector(setBlockQuoteLevel:))) {
                NCInstanceVoidNSUInteger(blank, @selector(setBlockQuoteLevel:), 1);
            }
            [rebuilt appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"
                attributes:blank ? @{ kTTStyleAttribute: blank } : @{}]];
        }
    };
    for (NSMutableDictionary *block in blocks) {
        if (block[@"rows"]) {
            NSMutableArray *rows = [NSMutableArray array];
            for (NSArray<NSMutableAttributedString *> *cells in block[@"rows"]) {
                NSMutableArray *row = [NSMutableArray array];
                for (NSMutableAttributedString *cell in cells) {
                    markdownApplyExtraMarks(cell);
                    if (holdsEscapes) {
                        markdownReleaseEscapes(cell, NO);
                    }
                    applyInlineTTAttributes(cell, NSMakeRange(0, cell.length));
                    [row addObject:markdownStoredText(cell)];
                }
                [rows addObject:row];
            }
            id table = composeCreateTableAttachment(note, @{ @"rows": rows }, warnings);
            NSAttributedString *glyph = attachmentGlyphAttributedString(table);
            if (!glyph) {
                failWithCode(@"materialization_failed", warnings.lastObject ?: @"Could not create the Markdown table");
            }
            bumpCloudChangeCount(table, @"notesctl markdown table");
            startParagraph(block);
            [rebuilt appendAttributedString:glyph];
            previousParagraphStyle = nil;
            above = block;
            continue;
        }
        NSMutableAttributedString *content = block[@"content"];
        while (content.length &&
               [content.string characterAtIndex:content.length - 1] == '\n') {
            [content deleteCharactersInRange:NSMakeRange(content.length - 1, 1)];
        }
        if (!content.length) {
            continue;
        }
        NSArray<NSPresentationIntent *> *intents = block[@"intents"];
        BOOL taskDone = NO;
        NSUInteger taskMarkerLength = 0;
        BOOL isTask =
            markdownListIntents(intents).firstObject.intentKind == NSPresentationIntentKindUnorderedList &&
            markdownTaskMarker(content.string, &taskDone, &taskMarkerLength);
        if (isTask && taskMarkerLength < content.length) {
            [content deleteCharactersInRange:NSMakeRange(0, taskMarkerLength)];
        }
        markdownApplyExtraMarks(content);
        if (holdsEscapes) {
            markdownReleaseEscapes(content, markdownIntentsContainKind(intents, NSPresentationIntentKindCodeBlock));
        }
        applyInlineTTAttributes(content, NSMakeRange(0, content.length));

        NSUInteger blockStyle = markdownBlockStyleForIntents(intents, isTask);
        if (blockStyle == kTTStyleChecklist || blockStyle == kTTStyleBulleted ||
            blockStyle == kTTStyleNumbered) {
            // A hard break is a line inside the item, not a new item.
            [content.mutableString replaceOccurrencesOfString:@"\n" withString:@"\u2028"
                options:0 range:NSMakeRange(0, content.length)];
        } else if (intents.firstObject.intentKind == NSPresentationIntentKindParagraph) {
            markdownApplyLineBreaks(content, plainBreak);
        }
        id todo = blockStyle == kTTStyleChecklist
            ? newChecklistTodo(taskDone)
            : nil;
        id paragraphStyle = newParagraphStyle(blockStyle, todo);
        NSUInteger listDepth = markdownListIntents(intents).count;
        if (listDepth > 1 && NCResponds(paragraphStyle, @selector(setIndent:))) {
            NCInstanceVoidNSUInteger(paragraphStyle, @selector(setIndent:), listDepth - 1);
        }
        NSPresentationIntent *list = markdownListIntents(intents).firstObject;
        if (blockStyle == kTTStyleNumbered && ![numberedLists containsObject:@(list.identity)]) {
            // Notes takes the number a list starts at from its first item.
            [numberedLists addObject:@(list.identity)];
            NSInteger ordinal = 1;
            for (NSPresentationIntent *intent in intents) {
                if (intent.intentKind == NSPresentationIntentKindListItem) {
                    ordinal = intent.ordinal;
                    break;
                }
            }
            if (ordinal > 1 && NCResponds(paragraphStyle, @selector(setStartingItemNumber:))) {
                NCInstanceVoidNSUInteger(paragraphStyle, @selector(setStartingItemNumber:), (NSUInteger)ordinal);
            }
        }
        if (paragraphStyle &&
            markdownIntentsContainKind(intents, NSPresentationIntentKindBlockQuote) &&
            NCResponds(paragraphStyle, @selector(setBlockQuoteLevel:))) {
            NCInstanceVoidNSUInteger(
                paragraphStyle,
                @selector(setBlockQuoteLevel:),
                1
            );
        }
        NSMutableAttributedString *stored = [markdownStoredText(content) mutableCopy];
        if (intents.firstObject.intentKind == NSPresentationIntentKindThematicBreak) {
            // Where Notes has no native divider, the parser's own line of text stays.
            NSAttributedString *divider = attachmentGlyphAttributedString(newDividerInlineAttachment(note));
            [stored setAttributedString:divider ?: stored];
        }
        if (paragraphStyle) {
            [stored addAttribute:kTTStyleAttribute value:paragraphStyle range:NSMakeRange(0, stored.length)];
        }
        startParagraph(block);
        [rebuilt appendAttributedString:stored];
        previousParagraphStyle = paragraphStyle;
        above = block;
    }
    return rebuilt;
}

static void applyAttributesToMergeableString(id mergeable, NSDictionary *attributes, NSRange range) {
    if (!mergeable || range.location == NSNotFound) {
        return;
    }
    @try {
        NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
        if (!content || NSMaxRange(range) > content.length) {
            return;
        }

        // ICTTMergeableAttributedString's setAttributes:range: replaces the
        // complete attribute dictionary.  Supplying only TTStyle therefore
        // strips unrelated inline metadata such as NSLink from the paragraph.
        // Snapshot every effective run and merge the requested attributes into
        // its complete dictionary before writing anything back.
        NSMutableArray<NSDictionary *> *updates = [NSMutableArray array];
        [content enumerateAttributesInRange:range
                                    options:0
                                 usingBlock:^(NSDictionary<NSAttributedStringKey, id> *existing,
                                              NSRange effectiveRange,
                                              __unused BOOL *stop) {
            NSMutableDictionary *merged = [existing mutableCopy] ?: [NSMutableDictionary dictionary];
            [merged addEntriesFromDictionary:attributes];
            [updates addObject:@{
                @"attributes": [merged copy],
                @"location": @(effectiveRange.location),
                @"length": @(effectiveRange.length),
            }];
        }];

        if (NCResponds(mergeable, @selector(setAttributes:range:))) {
            for (NSDictionary *update in updates) {
                NSRange effectiveRange = NSMakeRange(
                    [update[@"location"] unsignedIntegerValue],
                    [update[@"length"] unsignedIntegerValue]
                );
                NCInstanceVoidSetAttributesRange(
                    mergeable,
                    @selector(setAttributes:range:),
                    update[@"attributes"],
                    effectiveRange
                );
            }
            return;
        }
        for (NSDictionary *update in updates) {
            NSRange effectiveRange = NSMakeRange(
                [update[@"location"] unsignedIntegerValue],
                [update[@"length"] unsignedIntegerValue]
            );
            [content setAttributes:update[@"attributes"] range:effectiveRange];
        }
        if (NCResponds(mergeable, @selector(setEditsAttributedString:))) {
            NCInstanceVoid1(mergeable, @selector(setEditsAttributedString:), content);
        } else if (NCResponds(mergeable, @selector(setAttributedString:))) {
            NCInstanceVoid1(mergeable, @selector(setAttributedString:), content);
        }
    } @catch (NSException *exception) {
        failException(@"Could not apply TT attributes", exception);
    }
}

// Every body-mutating handler funnels its save through here, so this is the one
// place that can guarantee a body write is never left undirty. Mutating the
// note's mergeable string does not by itself advance the note's cloud change
// count, and a note whose change count did not move reports
// needsToBePushedToCloud == NO — the edit persists locally and never uploads.
// Stamp and bump here rather than in each caller; handlers that also bump
// explicitly are unaffected, since the change count is monotonic.
static void regenerateAndSaveNote(id note, id context) {
    @try {
        // Both selectors take BOOLs -- "regenerate the title?", "regenerate the
        // snippet?" (encodings B28@0:8B16B20B24 / B24@0:8B16B20) -- not the
        // title/snippet strings themselves. Passing NSStrings through the
        // id-typed NCInstanceVoid* trampolines fed each pointer's low byte to a
        // BOOL parameter, so regeneration ran (or not) at random. Mirror the
        // correctly-cast call in handleComposeNote: regenerate both, and this
        // is always a save of an existing note, so isNewNote is NO.
        if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
            ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(
                note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, NO);
        } else if (NCResponds(note, @selector(regenerateTitle:snippet:))) {
            ((void (*)(id, SEL, BOOL, BOOL))objc_msgSend)(
                note, @selector(regenerateTitle:snippet:), YES, YES);
        }
        stampNoteDates(note, NO);
        bumpCloudChangeCount(note, @"notesctl body write");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not save note", exception);
    }
}

// Whole checklist paragraphs, terminator included, classified by the style
// `show` reads: their first styled character's, terminator last. Empty items count.
static NSArray<NSValue *> *checklistParagraphRangesInString(NSAttributedString *string) {
    NSMutableArray<NSValue *> *ranges = [NSMutableArray array];
    NSString *fullText = string.string;
    [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                 options:NSStringEnumerationByParagraphs
                              usingBlock:^(__unused NSString *substring, __unused NSRange paragraphRange, NSRange enclosingRange, __unused BOOL *stop) {
        id paragraphStyle = editParagraphStyleForRange(string, enclosingRange, enclosingRange);
        if (paragraphStyleValue(paragraphStyle) == kTTStyleChecklist) {
            [ranges addObject:[NSValue valueWithRange:enclosingRange]];
        }
    }];
    return ranges;
}

// Items joined by line breaks. Each break carries the style of the item it
// ends, as Notes styles every terminator. The last item stays open unless
// `closeLast` is set (content follows the list) or the item is empty, which
// needs its own break to exist as a row at all.
static NSAttributedString *buildChecklistAttributedString(NSArray<NSString *> *items, NSArray<NSNumber *> *checkedStates, BOOL closeLast) {
    NSMutableAttributedString *result = [[NSMutableAttributedString alloc] init];
    for (NSUInteger index = 0; index < items.count; index++) {
        NSString *item = items[index];
        BOOL done = index < checkedStates.count ? checkedStates[index].boolValue : NO;
        NSUInteger itemStart = result.length;
        BOOL closed = index + 1 < items.count || closeLast || item.length == 0;
        NSString *line = closed ? [item stringByAppendingString:@"\n"] : item;
        [result appendAttributedString:[[NSAttributedString alloc] initWithString:line]];
        id todo = newChecklistTodo(done);
        id paragraphStyle = newParagraphStyle(kTTStyleChecklist, todo);
        if (paragraphStyle && line.length) {
            [result addAttribute:kTTStyleAttribute value:paragraphStyle range:NSMakeRange(itemStart, line.length)];
        }
    }
    return result;
}

// Notes keeps the paragraph style on every character, terminator included.
// Build the "\n" that closes the paragraph whose last character sits at `index`
// so the break carries that paragraph's style, not the style of the content
// spliced next to it.
static NSAttributedString *paragraphBreakAfterCharacter(NSAttributedString *content, NSUInteger index) {
    id paragraphStyle = index < content.length
        ? [content attribute:kTTStyleAttribute atIndex:index effectiveRange:NULL]
        : nil;
    if (!paragraphStyle && index < content.length) {
        // A token glyph, or the space after a tag pill, carries no paragraph
        // style of its own; read the paragraph's style instead.
        NSRange paragraph = [content.string paragraphRangeForRange:NSMakeRange(index, 0)];
        paragraphStyle = editParagraphStyleForRange(content, paragraph, paragraph);
    }
    NSDictionary *attributes = paragraphStyle
        ? @{ kTTStyleAttribute: paragraphStyle }
        : @{};
    return [[NSAttributedString alloc] initWithString:@"\n" attributes:attributes];
}

static void spliceRichContentInNote(id note, NSAttributedString *richContent, NSString *mode) {
    if (!richContent.length && ![mode isEqualToString:@"replace"]) {
        // Nothing to add; closing the last paragraph would leave a stray break.
        return;
    }
    id mergeable = noteMergeableString(note);
    if (!mergeable) {
        mergeable = newMergeableAttributedString();
        if (mergeable && NCResponds(note, @selector(setDocument:))) {
            NCInstanceVoid1(note, @selector(setDocument:), mergeable);
        }
    }
    if (!mergeable) {
        failWithCode(@"internal_error", @"Could not access note mergeable string");
    }

    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    if (!content) {
        content = [richContent mutableCopy];
    }

  @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        if ([mode isEqualToString:@"replace"]) {
            if (NCResponds(mergeable, @selector(replaceCharactersInRange:withAttributedString:))) {
                NSRange fullRange = NSMakeRange(0, content.length);
                NCInstanceVoidReplaceRange(mergeable, @selector(replaceCharactersInRange:withAttributedString:), fullRange, richContent);
            } else {
                failWithCode(@"internal_error", @"Mergeable string does not support replace");
            }
        } else if ([mode isEqualToString:@"prepend"]) {
            // Prepend goes below the title, above the existing body, as
            // compose prepend does: at index zero the Markdown's first line
            // would become the note's title.
            NSMutableAttributedString *insertion = [richContent mutableCopy];
            NSRange titleBreak = [content.string rangeOfString:@"\n"];
            NSUInteger prependIndex = 0;
            if (titleBreak.location != NSNotFound) {
                prependIndex = NSMaxRange(titleBreak);
            } else if (content.length) {
                // A title-only note: close the title with its own style.
                prependIndex = content.length;
                [insertion insertAttributedString:
                    paragraphBreakAfterCharacter(content, content.length - 1)
                                          atIndex:0];
            }
            // Parsed Markdown never ends with a terminator, so close its last
            // paragraph or it would merge into the body paragraph after it.
            if (prependIndex < content.length && insertion.length &&
                [insertion.string characterAtIndex:insertion.length - 1] != '\n') {
                [insertion appendAttributedString:
                    paragraphBreakAfterCharacter(insertion, insertion.length - 1)];
            }
            if (NCResponds(mergeable, @selector(insertAttributedString:atIndex:))) {
                NCInstanceVoidAttributedAtIndex(mergeable, @selector(insertAttributedString:atIndex:), insertion, prependIndex);
            } else {
                failWithCode(@"internal_error", @"Mergeable string does not support prepend");
            }
        } else {
            NSUInteger insertIndex = content.length;
            // A fresh note holds only its title paragraph with no terminator,
            // and existing notes usually end without one too. Close that last
            // paragraph first so the Markdown starts a new one instead of
            // continuing it ("TitleFirst heading").
            NSMutableAttributedString *insertion = [richContent mutableCopy];
            if (insertIndex && [content.string characterAtIndex:insertIndex - 1] != '\n') {
                [insertion insertAttributedString:
                    paragraphBreakAfterCharacter(content, insertIndex - 1)
                                          atIndex:0];
            }
            if (NCResponds(mergeable, @selector(insertAttributedString:atIndex:))) {
                NCInstanceVoidAttributedAtIndex(mergeable, @selector(insertAttributedString:atIndex:), insertion, insertIndex);
            } else {
                failWithCode(@"internal_error", @"Mergeable string does not support append");
            }
        }
        NCInstanceVoid0(note, @selector(endEditing));
    } @catch (NSException *exception) {
        failException(@"Could not update rich note content", exception);
    }
}

static NSString *canonicalSmartFolderQueryJSON(
    NSString *queryJSON,
    NSString **errorOut
) {
    if (![queryJSON isKindOfClass:[NSString class]] || queryJSON.length == 0) {
        if (errorOut) {
            *errorOut = @"queryJSON is required";
        }
        return nil;
    }
    NSData *input = [queryJSON dataUsingEncoding:NSUTF8StringEncoding];
    NSError *parseError = nil;
    id object = input
        ? [NSJSONSerialization JSONObjectWithData:input options:0 error:&parseError]
        : nil;
    if (![object isKindOfClass:[NSDictionary class]]) {
        if (errorOut) {
            *errorOut = parseError.localizedDescription ?:
                @"queryJSON must encode a JSON object";
        }
        return nil;
    }
    NSError *writeError = nil;
    NSData *canonical = [NSJSONSerialization dataWithJSONObject:object
                                                        options:NSJSONWritingSortedKeys
                                                          error:&writeError];
    if (!canonical || writeError) {
        if (errorOut) {
            *errorOut = writeError.localizedDescription ?:
                @"queryJSON could not be canonicalized";
        }
        return nil;
    }
    return [[NSString alloc] initWithData:canonical encoding:NSUTF8StringEncoding];
}

typedef struct {
    NSUInteger nodes;
    NSUInteger filters;
} NCSmartFolderQueryState;

static BOOL smartFolderDictionaryHasExactlyKeys(
    NSDictionary *dictionary,
    NSArray<NSString *> *keys
) {
    return dictionary.count == keys.count &&
        [[NSSet setWithArray:dictionary.allKeys]
            isEqualToSet:[NSSet setWithArray:keys]];
}

static BOOL smartFolderJSONInteger(id value, NSInteger minimum, NSInteger maximum) {
    if (![value isKindOfClass:[NSNumber class]] || NCIsJSONBoolean(value)) {
        return NO;
    }
    double number = [value doubleValue];
    return isfinite(number) && floor(number) == number &&
        number >= minimum && number <= maximum;
}

static BOOL smartFolderJSONFiniteNumber(id value) {
    return [value isKindOfClass:[NSNumber class]] &&
        !NCIsJSONBoolean(value) && isfinite([value doubleValue]);
}

static NSString *smartFolderStandardizedTag(NSString *requested) {
    Class hashtagClass = NCClass(@"ICHashtag");
    if (!NCClassResponds(
            hashtagClass,
            @selector(standardizedHashtagRepresentationForDisplayText:))) {
        return nil;
    }
    id value = NCCall1(
        hashtagClass,
        @selector(standardizedHashtagRepresentationForDisplayText:),
        requested
    );
    return [value isKindOfClass:[NSString class]] && [value length]
        ? value
        : nil;
}

static NSString *smartFolderTagValue(id tag, NSString *key) {
    @try {
        id value = [tag valueForKey:key];
        return [value isKindOfClass:[NSString class]] ? value : nil;
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static NSArray *smartFolderTagsMatching(
    NSString *standardized,
    id account,
    id context,
    BOOL inDestinationAccount,
    NSString **errorOut
) {
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        if (errorOut) {
            *errorOut = @"Could not query native hashtags";
        }
        return nil;
    }
    NSFetchRequest *request = [NSFetchRequest
        fetchRequestWithEntityName:@"ICHashtag"];
    NSError *fetchError = nil;
    NSArray *tags = [(NSManagedObjectContext *)context
        executeFetchRequest:request
        error:&fetchError];
    if (!tags) {
        if (errorOut) {
            *errorOut = fetchError.localizedDescription ?:
                @"Could not query native hashtags";
        }
        return nil;
    }
    NSMutableArray *matches = [NSMutableArray array];
    for (id tag in tags) {
        if (objectMarkedForDeletion(tag) ||
            ![standardized isEqualToString:
                smartFolderTagValue(tag, @"standardizedContent")]) {
            continue;
        }
        id tagAccount = nil;
        @try {
            tagAccount = [tag valueForKey:@"account"];
        } @catch (__unused NSException *exception) {
        }
        BOOL sameAccount = managedObjectsRepresentSameRecord(tagAccount, account);
        if (sameAccount == inDestinationAccount) {
            [matches addObject:tag];
        }
    }
    return matches;
}

static NSString *resolveSmartFolderTag(
    NSString *requested,
    id account,
    id context,
    NSMutableArray<NSDictionary *> *resolvedTags,
    NSMutableSet<NSString *> *reportedTags
) {
    if (![requested isKindOfClass:[NSString class]] || !requested.length ||
        requested.length > 1024 ||
        ![requested isEqualToString:
            [requested stringByTrimmingCharactersInSet:
                [NSCharacterSet whitespaceAndNewlineCharacterSet]]] ||
        [requested rangeOfCharacterFromSet:
            [NSCharacterSet controlCharacterSet]].location != NSNotFound) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder tag filters require a non-empty tag name"
        );
    }
    NSString *standardized = smartFolderStandardizedTag(requested);
    if (!standardized.length) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:
                @"Smart-folder tag '%@' could not be standardized", requested]
        );
    }
    NSString *lookupError = nil;
    NSArray *matches = smartFolderTagsMatching(
        standardized, account, context, YES, &lookupError
    );
    if (!matches) {
        failWithCode(
            @"verification_failed",
            lookupError ?: @"Could not query native hashtags"
        );
    }
    if (matches.count > 1) {
        failWithCode(
            @"conflict",
            [NSString stringWithFormat:
                @"Tag #%@ is ambiguous in the destination account",
                [requested hasPrefix:@"#"]
                    ? [requested substringFromIndex:1]
                    : requested]
        );
    }
    if (matches.count == 0) {
        NSArray *crossAccount = smartFolderTagsMatching(
            standardized, account, context, NO, &lookupError
        );
        if (!crossAccount) {
            failWithCode(
                @"verification_failed",
                lookupError ?: @"Could not query native hashtags"
            );
        }
        failWithCode(
            @"invalid_request",
            crossAccount.count
                ? [NSString stringWithFormat:
                    @"Tag #%@ exists only in another account",
                    [requested hasPrefix:@"#"]
                        ? [requested substringFromIndex:1]
                        : requested]
                : [NSString stringWithFormat:
                    @"Tag #%@ does not exist in the destination account",
                    [requested hasPrefix:@"#"]
                        ? [requested substringFromIndex:1]
                        : requested]
        );
    }
    id tag = matches.firstObject;
    if (![reportedTags containsObject:standardized]) {
        NSString *identifier = objectIdentifier(tag);
        NSString *displayText = smartFolderTagValue(tag, @"displayText");
        if (!identifier.length || !displayText.length) {
            failWithCode(
                @"internal_error",
                @"Resolved smart-folder tag has incomplete native metadata"
            );
        }
        [reportedTags addObject:standardized];
        [resolvedTags addObject:@{
            @"requested": requested,
            @"standardizedContent": standardized,
            @"displayText": displayText,
            @"identifier": identifier,
        }];
    }
    return standardized;
}

static NSString *resolveSmartFolderFolderIdentifier(
    NSString *requested,
    id account,
    id context
) {
    if (![requested isKindOfClass:[NSString class]] || !requested.length ||
        requested.length > 1024 ||
        ![requested isEqualToString:
            [requested stringByTrimmingCharactersInSet:
                [NSCharacterSet whitespaceAndNewlineCharacterSet]]] ||
        [requested rangeOfCharacterFromSet:
            [NSCharacterSet controlCharacterSet]].location != NSNotFound) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder folder filters require an exact stable identifier"
        );
    }
    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:requested];
    NSString *identifier = uuid ? uuid.UUIDString.uppercaseString : requested;
    NSMutableArray *destinationMatches = [NSMutableArray array];
    NSMutableArray *otherAccountMatches = [NSMutableArray array];
    for (id folder in fetchAll(context, @"ICFolder")) {
        if (objectMarkedForDeletion(folder) ||
            ![identifier isEqualToString:objectIdentifier(folder)]) {
            continue;
        }
        if (folderBelongsToAccount(folder, account)) {
            [destinationMatches addObject:folder];
        } else {
            [otherAccountMatches addObject:folder];
        }
    }
    if (destinationMatches.count > 1) {
        failWithCode(
            @"conflict",
            @"Folder filter identifier is ambiguous in the destination account"
        );
    }
    if (destinationMatches.count == 0) {
        failWithCode(
            @"invalid_request",
            otherAccountMatches.count
                ? @"Folder filter belongs to another account"
                : @"Folder filter identifier was not found in the destination account"
        );
    }
    id folder = destinationMatches.firstObject;
    if (smartFolderType(folder) != 0) {
        failWithCode(
            @"invalid_request",
            @"Folder filters may target only active ordinary folders"
        );
    }
    return objectIdentifier(folder);
}

static id normalizeSmartFolderFilterNode(
    id node,
    id account,
    id context,
    NSUInteger depth,
    NCSmartFolderQueryState *state,
    NSMutableArray<NSDictionary *> *resolvedTags,
    NSMutableSet<NSString *> *reportedTags
) {
    if (depth > kMaxSmartFolderQueryDepth ||
        ++state->nodes > kMaxSmartFolderQueryNodes) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder query exceeds the supported complexity limit"
        );
    }
    if (![node isKindOfClass:[NSDictionary class]] ||
        [(NSDictionary *)node count] != 1) {
        failWithCode(
            @"invalid_request",
            @"Every smart-folder query clause must be a one-key object"
        );
    }
    NSDictionary *clause = (NSDictionary *)node;
    NSString *key = clause.allKeys.firstObject;
    id value = clause[key];
    if ([key isEqualToString:@"and"] || [key isEqualToString:@"or"]) {
        if (![value isKindOfClass:[NSArray class]] ||
            [(NSArray *)value count] == 0) {
            failWithCode(
                @"invalid_request",
                @"Smart-folder and/or operators require a non-empty clause array"
            );
        }
        NSMutableArray *children = [NSMutableArray array];
        for (id child in (NSArray *)value) {
            [children addObject:normalizeSmartFolderFilterNode(
                child,
                account,
                context,
                depth + 1,
                state,
                resolvedTags,
                reportedTags
            )];
        }
        return @{ key: children };
    }
    if ([key isEqualToString:@"not"]) {
        return @{
            key: normalizeSmartFolderFilterNode(
                value,
                account,
                context,
                depth + 1,
                state,
                resolvedTags,
                reportedTags
            ),
        };
    }
    if (++state->filters > kMaxSmartFolderQueryFilters) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder query has too many filters"
        );
    }
    NSSet *booleanFilters = [NSSet setWithArray:@[
        @"checklist", @"checklistInProgress", @"checklistCompleted",
        @"attachment", @"pinned", @"systemPaper",
        @"passwordProtected", @"shared", @"mention", @"tagged",
        @"deleted",
    ]];
    if ([booleanFilters containsObject:key]) {
        if (!NCIsJSONBoolean(value)) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:
                    @"Smart-folder %@ filter must be true or false", key]
            );
        }
        return clause;
    }
    if ([key isEqualToString:@"attachmentSection"]) {
        if (!smartFolderJSONInteger(value, 1, 7)) {
            failWithCode(
                @"invalid_request",
                @"Smart-folder attachmentSection must be an integer from 1 to 7"
            );
        }
        return clause;
    }
    if ([key isEqualToString:@"tag"]) {
        return @{
            key: resolveSmartFolderTag(
                value,
                account,
                context,
                resolvedTags,
                reportedTags
            ),
        };
    }
    if ([key isEqualToString:@"folder"]) {
        return @{
            key: resolveSmartFolderFolderIdentifier(value, account, context),
        };
    }
    if ([key isEqualToString:@"creationDateRelativeRange"] ||
        [key isEqualToString:@"modificationDateRelativeRange"]) {
        BOOL builtIn = [value isKindOfClass:[NSDictionary class]] &&
            smartFolderDictionaryHasExactlyKeys(value, @[@"type"]) &&
            smartFolderJSONInteger(value[@"type"], 0, 5);
        BOOL custom = [value isKindOfClass:[NSDictionary class]] &&
            smartFolderDictionaryHasExactlyKeys(
                value, @[@"type", @"customAmount", @"customUnit"]
            ) &&
            smartFolderJSONInteger(value[@"type"], 6, 6) &&
            smartFolderJSONInteger(
                value[@"customAmount"], 1, NSIntegerMax
            ) &&
            smartFolderJSONInteger(value[@"customUnit"], 0, 4);
        if (!builtIn && !custom) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:
                    @"Smart-folder %@ requires type 0...5, or type 6 with a positive customAmount and customUnit 0...4",
                    key]
            );
        }
        return clause;
    }
    if ([key isEqualToString:@"creationDateRange"] ||
        [key isEqualToString:@"modificationDateRange"]) {
        if (![value isKindOfClass:[NSDictionary class]] ||
            !smartFolderDictionaryHasExactlyKeys(
                value, @[@"fromDate", @"toDate"]
            ) ||
            !smartFolderJSONFiniteNumber(value[@"fromDate"]) ||
            !smartFolderJSONFiniteNumber(value[@"toDate"]) ||
            [value[@"fromDate"] doubleValue] > [value[@"toDate"] doubleValue]) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:
                    @"Smart-folder %@ requires finite ordered fromDate/toDate values",
                    key]
            );
        }
        return clause;
    }
    if ([key isEqualToString:@"sharedParticipant"] ||
        [key isEqualToString:@"mentionParticipant"]) {
        if (![value isKindOfClass:[NSString class]] ||
            ![(NSString *)value length] || [(NSString *)value length] > 1024 ||
            [(NSString *)value rangeOfCharacterFromSet:
                [NSCharacterSet controlCharacterSet]].location != NSNotFound) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:
                    @"Smart-folder %@ requires a participant identifier", key]
            );
        }
        return clause;
    }
    failWithCode(
        @"invalid_request",
        [NSString stringWithFormat:
            @"Unsupported smart-folder query filter: %@", key ?: @"(null)"]
    );
    return nil;
}

static NSSet<NSString *> *smartFolderStringValues(
    NSString *queryJSON,
    NSString *key
) {
    NSData *data = [queryJSON dataUsingEncoding:NSUTF8StringEncoding];
    id object = data
        ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil]
        : nil;
    if (!object) {
        return nil;
    }
    NSMutableSet<NSString *> *values = [NSMutableSet set];
    NSMutableArray *pending = [NSMutableArray arrayWithObject:object];
    NSUInteger visited = 0;
    while (pending.count) {
        id node = pending.lastObject;
        [pending removeLastObject];
        if (++visited > kMaxSmartFolderQueryNodes) {
            return nil;
        }
        if ([node isKindOfClass:[NSArray class]]) {
            [pending addObjectsFromArray:node];
            continue;
        }
        if (![node isKindOfClass:[NSDictionary class]]) {
            continue;
        }
        for (id candidate in (NSDictionary *)node) {
            id value = ((NSDictionary *)node)[candidate];
            if ([candidate isEqual:key] &&
                [value isKindOfClass:[NSString class]]) {
                [values addObject:value];
            } else if ([value isKindOfClass:[NSArray class]] ||
                       [value isKindOfClass:[NSDictionary class]]) {
                [pending addObject:value];
            }
        }
    }
    return values;
}

static NSString *smartFolderQueryJSON(id folder);
static BOOL editBoolForSelector(id object, SEL selector);

static NSString *singleWrapperSmartFolderQueryJSON(
    NSString *queryJSON,
    NSString **errorOut
) {
    NSString *canonical = canonicalSmartFolderQueryJSON(queryJSON, errorOut);
    NSData *data = [canonical dataUsingEncoding:NSUTF8StringEncoding];
    NSDictionary *document = data
        ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil]
        : nil;
    if (!smartFolderDictionaryHasExactlyKeys(
            document, @[@"entity", @"type"]) ||
        ![document[@"entity"] isEqualToString:@"note"] ||
        ![document[@"type"] isKindOfClass:[NSDictionary class]]) {
        if (errorOut) {
            *errorOut = @"NotesShared generated an invalid smart-folder document";
        }
        return nil;
    }

    id body = document[@"type"];
    BOOL hasDeletedWrapper = NO;
    BOOL includeRecentlyDeleted = NO;
    NSUInteger depth = 0;
    for (; depth < kMaxSmartFolderQueryDepth; depth++) {
        if (![body isKindOfClass:[NSDictionary class]] ||
            [(NSDictionary *)body count] != 1 ||
            ![body[@"and"] isKindOfClass:[NSArray class]]) {
            break;
        }
        NSArray *outer = body[@"and"];
        if (outer.count == 1 &&
            [outer[0] isKindOfClass:[NSDictionary class]]) {
            body = outer[0];
            continue;
        }
        if (outer.count != 2 ||
            ![outer[0] isKindOfClass:[NSDictionary class]] ||
            !smartFolderDictionaryHasExactlyKeys(outer[0], @[@"deleted"]) ||
            !NCIsJSONBoolean(outer[0][@"deleted"])) {
            break;
        }
        BOOL candidate = [outer[0][@"deleted"] boolValue];
        if (hasDeletedWrapper && candidate != includeRecentlyDeleted) {
            if (errorOut) {
                *errorOut = @"NotesShared regeneration changed the deleted filter";
            }
            return nil;
        }
        hasDeletedWrapper = YES;
        includeRecentlyDeleted = candidate;
        body = outer[1];
    }
    if (depth == kMaxSmartFolderQueryDepth || !hasDeletedWrapper ||
        ![body isKindOfClass:[NSDictionary class]] ||
        [(NSDictionary *)body count] != 1) {
        if (errorOut) {
            *errorOut = @"NotesShared generated an invalid smart-folder wrapper";
        }
        return nil;
    }
    id operator = body;
    if (!body[@"and"] && !body[@"or"]) {
        operator = @{ @"and": @[body] };
    }
    NSDictionary *singleWrapper = @{
        @"entity": @"note",
        @"type": @{
            @"and": @[
                @{ @"deleted": @(includeRecentlyDeleted) },
                operator,
            ],
        },
    };
    NSData *result = [NSJSONSerialization
        dataWithJSONObject:singleWrapper
        options:NSJSONWritingSortedKeys
        error:nil];
    return result
        ? [[NSString alloc] initWithData:result encoding:NSUTF8StringEncoding]
        : nil;
}

static NSDictionary *validateNativeSmartFolderQuery(
    NSString *queryJSON,
    id account,
    id context
) {
    Class folderClass = NCClass(@"ICFolder");
    Class queryClass = NCClass(@"ICQueryObjC");
    NSSet<NSString *> *expectedTags =
        smartFolderStringValues(queryJSON, @"tag");
    NSSet<NSString *> *expectedFolders =
        smartFolderStringValues(queryJSON, @"folder");
    NSSet<NSString *> *expectedSharedParticipants =
        smartFolderStringValues(queryJSON, @"sharedParticipant");
    NSSet<NSString *> *expectedMentionParticipants =
        smartFolderStringValues(queryJSON, @"mentionParticipant");
    if (!expectedTags || !expectedFolders || !expectedSharedParticipants ||
        !expectedMentionParticipants) {
        return @{
            @"error": @"Smart-folder query exceeds the supported complexity limit",
        };
    }
    id destinationAccountObjectID = [account isKindOfClass:[NSManagedObject class]]
        ? [(NSManagedObject *)account objectID]
        : nil;
    if (!destinationAccountObjectID) {
        return @{ @"error": @"Smart-folder account has no object ID" };
    }
    id temporaryFolder = nil;
    NSManagedObjectContext *moc = [context isKindOfClass:[NSManagedObjectContext class]]
        ? (NSManagedObjectContext *)context
        : nil;
    NSSet *insertedBeforeValidation = [moc.insertedObjects copy] ?: [NSSet set];
    @try {
        temporaryFolder = NCCall1(
            folderClass, @selector(newFolderInAccount:), account
        );
        if (!temporaryFolder) {
            return @{ @"error": @"Could not create a native query validator" };
        }
        NCInstanceVoid1(
            temporaryFolder,
            @selector(setSmartFolderQueryJSON:),
            queryJSON
        );
        NCInstanceVoidShort(
            temporaryFolder, @selector(setFolderType:), (short)2
        );
        id query = NCInstance0(
            temporaryFolder, @selector(smartFolderQueryObjC)
        );
        if (!query || !NCInstanceBOOL0(query, @selector(canBeEdited)) ||
            !NCInstance0(query, @selector(predicate))) {
            return @{ @"error": @"NotesShared rejected the smart-folder query" };
        }
        NSString *entityName = NCInstance0(query, @selector(entityName));
        if (![entityName isKindOfClass:[NSString class]] ||
            ![entityName isEqualToString:@"ICNote"]) {
            return @{ @"error": @"NotesShared resolved the wrong query entity" };
        }
        id filterSelection = NCInstance2(
            query,
            @selector(filterSelectionWithManagedObjectContext:account:),
            context,
            destinationAccountObjectID
        );
        if (!filterSelection ||
            !NCInstanceBOOL0(filterSelection, @selector(isValid)) ||
            NCInstanceBOOL0(filterSelection, @selector(isEmpty)) ||
            NCInstanceBOOL0(filterSelection, @selector(hasEmptySelection))) {
            return @{
                @"error": @"NotesShared could not resolve every smart-folder filter",
            };
        }
        for (NSString *selectorName in @[
            @"emptyFilterTypeSelections",
            @"invalidFilterTypeSelectionCombinations",
            @"incompatibleLockedNotesFilterTypeSelections",
        ]) {
            id values = NCInstance0(
                filterSelection, NSSelectorFromString(selectorName)
            );
            if ([values respondsToSelector:@selector(count)] && [values count]) {
                return @{
                    @"error": @"NotesShared reports incompatible smart-folder filters",
                };
            }
        }
        NSArray *filterTypes = NCInstance0(
            filterSelection, @selector(filterTypeSelections)
        );
        if (![filterTypes isKindOfClass:[NSArray class]] || !filterTypes.count) {
            return @{
                @"error": @"NotesShared produced no smart-folder filter types",
            };
        }
        NSMutableSet<NSString *> *nativeFolderIdentifiers =
            [NSMutableSet set];
        NSMutableSet<NSString *> *nativeSharedParticipants =
            [NSMutableSet set];
        NSMutableSet<NSString *> *nativeMentionParticipants =
            [NSMutableSet set];
        for (id filter in filterTypes ?: @[]) {
            if (NCResponds(filter, @selector(isEmpty)) &&
                NCInstanceBOOL0(filter, @selector(isEmpty))) {
                return @{
                    @"error": @"NotesShared left a smart-folder filter unresolved",
                };
            }
            if (NCResponds(filter, @selector(unresolvedParticipants))) {
                id unresolved = NCInstance0(
                    filter, @selector(unresolvedParticipants)
                );
                if ([unresolved respondsToSelector:@selector(count)] &&
                    [unresolved count]) {
                    return @{
                        @"error": @"Smart-folder participant filter is unresolved",
                    };
                }
            }
            NSUInteger filterType = NCInstanceUInteger0(
                filter, @selector(filterType)
            );
            if (filterType == 7) {
                id identifiers = NCInstance0(
                    filter, @selector(folderIdentifiers)
                );
                if ([identifiers respondsToSelector:@selector(allObjects)]) {
                    [nativeFolderIdentifiers addObjectsFromArray:
                        [identifiers allObjects]];
                } else if ([identifiers isKindOfClass:[NSArray class]]) {
                    [nativeFolderIdentifiers addObjectsFromArray:identifiers];
                }
            }
            if (filterType == 3 || filterType == 4) {
                id filterAccountObjectID = NCInstance0(
                    filter, @selector(accountObjectID)
                );
                if (!filterAccountObjectID ||
                    ![filterAccountObjectID isEqual:
                        destinationAccountObjectID]) {
                    return @{
                        @"error": @"Smart-folder participant filter resolved in another account",
                    };
                }
                id participantUserIDs = NCInstance0(
                    filter, @selector(participantUserIDs)
                );
                NSMutableSet *destination = filterType == 3
                    ? nativeSharedParticipants
                    : nativeMentionParticipants;
                if ([participantUserIDs respondsToSelector:
                        @selector(allObjects)]) {
                    [destination addObjectsFromArray:
                        [participantUserIDs allObjects]];
                }
            }
        }
        if (![nativeFolderIdentifiers isEqualToSet:expectedFolders]) {
            return @{
                @"error": @"NotesShared resolved different smart-folder folders",
            };
        }
        if (![nativeSharedParticipants
                isEqualToSet:expectedSharedParticipants] ||
            ![nativeMentionParticipants
                isEqualToSet:expectedMentionParticipants]) {
            return @{
                @"error": @"NotesShared resolved different smart-folder participants",
            };
        }
        id tagSelection = NCInstance1(
            query,
            @selector(tagSelectionWithManagedObjectContext:),
            context
        );
        NSMutableSet<NSString *> *nativeTags = [NSMutableSet set];
        for (NSString *selectorName in @[
            @"unresolvedTagIdentifiers",
            @"unresolvedIncludedTagIdentifiers",
            @"unresolvedExcludedTagIdentifiers",
        ]) {
            id unresolved = NCInstance0(
                tagSelection, NSSelectorFromString(selectorName)
            );
            if ([unresolved respondsToSelector:@selector(count)] &&
                [unresolved count]) {
                return @{
                    @"error": @"Smart-folder tag filter is unresolved",
                };
            }
        }
        for (NSString *selectorName in @[
            @"includedTagIdentifiers", @"excludedTagIdentifiers",
        ]) {
            id identifiers = NCInstance0(
                tagSelection, NSSelectorFromString(selectorName)
            );
            if ([identifiers respondsToSelector:@selector(allObjects)]) {
                [nativeTags addObjectsFromArray:[identifiers allObjects]];
            } else if ([identifiers isKindOfClass:[NSArray class]]) {
                [nativeTags addObjectsFromArray:identifiers];
            }
        }
        if (![nativeTags isEqualToSet:expectedTags]) {
            return @{
                @"error": @"NotesShared resolved different smart-folder tags",
            };
        }
        for (NSString *standardized in expectedTags) {
            NSString *lookupError = nil;
            NSArray *matches = smartFolderTagsMatching(
                standardized, account, context, YES, &lookupError
            );
            if (!matches) {
                return @{
                    @"error": lookupError ?: @"Could not query native hashtags",
                };
            }
            if (matches.count != 1) {
                return @{
                    @"error": @"Smart-folder tag is not unique in the destination account",
                };
            }
        }
        id regeneratedQuery = NCCall1(
            queryClass,
            @selector(objc_queryForNotesMatchingFilterSelection:),
            filterSelection
        );
        if (!regeneratedQuery ||
            !NCInstanceBOOL0(regeneratedQuery, @selector(canBeEdited)) ||
            !NCInstance0(regeneratedQuery, @selector(predicate))) {
            return @{
                @"error": @"NotesShared could not regenerate the smart-folder query",
            };
        }
        NCInstanceVoid1(
            temporaryFolder,
            @selector(setSmartFolderQueryObjC:),
            regeneratedQuery
        );
        NSString *regeneratedJSON = smartFolderQueryJSON(temporaryFolder);
        NSString *canonicalError = nil;
        NSString *nativeCanonicalJSON = singleWrapperSmartFolderQueryJSON(
            regeneratedJSON, &canonicalError
        );
        if (!nativeCanonicalJSON.length) {
            return @{
                @"error": canonicalError ?:
                    @"NotesShared generated invalid smart-folder JSON",
            };
        }
        for (NSString *key in @[
            @"tag", @"folder", @"sharedParticipant", @"mentionParticipant",
        ]) {
            if (![smartFolderStringValues(queryJSON, key)
                    isEqualToSet:smartFolderStringValues(
                        nativeCanonicalJSON, key
                    )]) {
                return @{
                    @"error": @"NotesShared regeneration changed smart-folder semantics",
                };
            }
        }
        NCInstanceVoid1(
            temporaryFolder,
            @selector(setSmartFolderQueryJSON:),
            nativeCanonicalJSON
        );
        id nativeQuery = NCInstance0(
            temporaryFolder, @selector(smartFolderQueryObjC)
        );
        id nativeSelection = NCInstance2(
            nativeQuery,
            @selector(filterSelectionWithManagedObjectContext:account:),
            context,
            destinationAccountObjectID
        );
        NSArray *nativeFilterTypes = NCInstance0(
            nativeSelection, @selector(filterTypeSelections)
        );
        if (!nativeQuery || !nativeSelection ||
            !NCInstanceBOOL0(nativeSelection, @selector(isValid)) ||
            ![nativeFilterTypes isKindOfClass:[NSArray class]] ||
            nativeFilterTypes.count != filterTypes.count) {
            return @{
                @"error": @"NotesShared regeneration changed smart-folder filter types",
            };
        }
        return @{
            @"nativeQueryValidated": @YES,
            @"nativeMinimumSupportedVersion": @(
                NCInstanceUInteger0(nativeQuery, @selector(minimumSupportedVersion))
            ),
            @"nativeFilterTypeCount": @(nativeFilterTypes.count),
            @"nativeCanonicalQueryJSON": nativeCanonicalJSON,
        };
    } @catch (NSException *exception) {
        return @{
            @"error": [NSString stringWithFormat:
                @"NotesShared rejected the smart-folder query: %@",
                exception.reason ?: exception.name],
        };
    } @finally {
        // +newFolderInAccount: also inserts the folder's ICCloudState, and
        // deleting the unsaved folder leaves that row to be saved with no
        // owner. Remove everything the validator inserted.
        for (NSManagedObject *object in moc.insertedObjects.allObjects) {
            if (![insertedBeforeValidation containsObject:object]) {
                [moc deleteObject:object];
            }
        }
        [moc processPendingChanges];
    }
}

static NSDictionary *requireResolvedSmartFolderQuery(
    NSDictionary *cmd,
    id account,
    id context
) {
    id queryJSON = cmd[@"queryJSON"];
    NSString *error = nil;
    NSString *requestedCanonical = canonicalSmartFolderQueryJSON(
        queryJSON, &error
    );
    if (!requestedCanonical.length) {
        failWithCode(@"invalid_request", error ?: @"queryJSON is invalid");
    }
    NSData *data = [requestedCanonical dataUsingEncoding:NSUTF8StringEncoding];
    NSDictionary *document = [NSJSONSerialization JSONObjectWithData:data
                                                              options:0
                                                                error:nil];
    if (!smartFolderDictionaryHasExactlyKeys(
            document, @[@"entity", @"type"]) ||
        ![document[@"entity"] isKindOfClass:[NSString class]] ||
        ![document[@"entity"] isEqualToString:@"note"] ||
        ![document[@"type"] isKindOfClass:[NSDictionary class]]) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder query must contain only entity=note and a type object"
        );
    }
    NSDictionary *type = document[@"type"];
    id body = type;
    BOOL includeRecentlyDeleted = NO;
    BOOL hasOuterDeletedWrapper = NO;
    NSUInteger strippedDepth = 0;
    for (; strippedDepth < kMaxSmartFolderQueryDepth; strippedDepth++) {
        if (![body isKindOfClass:[NSDictionary class]] ||
            [(NSDictionary *)body count] != 1 ||
            ![body[@"and"] isKindOfClass:[NSArray class]]) {
            break;
        }
        NSArray *outer = body[@"and"];
        if (outer.count == 1 &&
            [outer[0] isKindOfClass:[NSDictionary class]]) {
            body = outer[0];
            continue;
        }
        if (outer.count != 2 ||
            ![outer[0] isKindOfClass:[NSDictionary class]] ||
            !smartFolderDictionaryHasExactlyKeys(outer[0], @[@"deleted"])) {
            break;
        }
        if (!NCIsJSONBoolean(outer[0][@"deleted"])) {
            failWithCode(
                @"invalid_request",
                @"Smart-folder deleted wrapper must be true or false"
            );
        }
        BOOL candidate = [outer[0][@"deleted"] boolValue];
        if (hasOuterDeletedWrapper && candidate != includeRecentlyDeleted) {
            failWithCode(
                @"invalid_request",
                @"Smart-folder query has conflicting deleted wrappers"
            );
        }
        hasOuterDeletedWrapper = YES;
        includeRecentlyDeleted = candidate;
        body = outer[1];
    }
    NCSmartFolderQueryState state = {0, 0};
    NSMutableArray<NSDictionary *> *resolvedTags = [NSMutableArray array];
    NSMutableSet<NSString *> *reportedTags = [NSMutableSet set];
    id normalizedBody = normalizeSmartFolderFilterNode(
        body,
        account,
        context,
        strippedDepth,
        &state,
        resolvedTags,
        reportedTags
    );
    if (state.filters == 0) {
        failWithCode(
            @"invalid_request",
            @"Smart-folder query must contain at least one filter"
        );
    }
    id normalizedOperator = normalizedBody;
    if (![normalizedBody isKindOfClass:[NSDictionary class]] ||
        [(NSDictionary *)normalizedBody count] != 1 ||
        (!normalizedBody[@"and"] && !normalizedBody[@"or"])) {
        normalizedOperator = @{ @"and": @[normalizedBody] };
    }
    NSDictionary *normalizedDocument = @{
        @"entity": @"note",
        @"type": @{
            @"and": @[
                @{ @"deleted": @(includeRecentlyDeleted) },
                normalizedOperator,
            ],
        },
    };
    NSData *normalizedData = [NSJSONSerialization
        dataWithJSONObject:normalizedDocument
        options:NSJSONWritingSortedKeys
        error:nil];
    NSString *normalizedJSON = [[NSString alloc]
        initWithData:normalizedData
        encoding:NSUTF8StringEncoding];
    NSDictionary *nativeValidation = validateNativeSmartFolderQuery(
        normalizedJSON, account, context
    );
    NSString *nativeError = [nativeValidation[@"error"]
        isKindOfClass:[NSString class]] ? nativeValidation[@"error"] : nil;
    if (nativeError.length) {
        failWithCode(@"invalid_request", nativeError);
    }
    NSString *nativeCanonicalJSON = [nativeValidation[
        @"nativeCanonicalQueryJSON"] isKindOfClass:[NSString class]]
        ? nativeValidation[@"nativeCanonicalQueryJSON"]
        : nil;
    if (!nativeCanonicalJSON.length) {
        failWithCode(
            @"invalid_request",
            @"NotesShared did not return canonical smart-folder JSON"
        );
    }
    BOOL queryNormalized =
        ![requestedCanonical isEqualToString:nativeCanonicalJSON];
    BOOL outerDeletedWrapperAdded = !hasOuterDeletedWrapper;
    return @{
        @"requestedQueryJSON": requestedCanonical,
        @"queryJSON": nativeCanonicalJSON,
        @"queryNormalized": @(queryNormalized),
        @"outerDeletedWrapperAdded": @(outerDeletedWrapperAdded),
        @"resolvedTags": resolvedTags,
        @"filterCount": nativeValidation[@"nativeFilterTypeCount"] ?: @0,
        @"nativeQueryValidated": @YES,
        @"nativeMinimumSupportedVersion":
            nativeValidation[@"nativeMinimumSupportedVersion"] ?: @0,
    };
}

static id resolveCloudObject(NSString *identifier, id context) {
    if (!identifier.length) {
        return nil;
    }
    Class cloudClass = NCClass(@"ICCloudSyncingObject");
    if (cloudClass && NCClassResponds(cloudClass, @selector(cloudObjectWithIdentifier:context:))) {
        return NCCall2(cloudClass, @selector(cloudObjectWithIdentifier:context:), identifier, context);
    }
    return nil;
}

static id audioModelForAttachment(id attachment) {
    if (!attachment) {
        return nil;
    }
    @try {
        if (NCResponds(attachment, @selector(audioModel))) {
            return NCInstance0(attachment, @selector(audioModel));
        }
        Class audioModelClass = NCClass(@"ICAttachmentAudioModel");
        if (audioModelClass && [audioModelClass instancesRespondToSelector:@selector(initWithAttachment:)]) {
            return NCAllocInit(audioModelClass, @selector(initWithAttachment:), attachment);
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static id firstAudioAttachmentInNote(id note) {
    if (!note) {
        return nil;
    }
    @try {
        NSArray *attachments = NCInstance0(note, @selector(attachmentsInOrder));
        if (!attachments.count) {
            attachments = NCInstance0(note, @selector(visibleAttachments));
        }
        for (id attachment in attachments) {
            if (NCInstanceBOOL0(attachment, @selector(isAudio))) {
                return attachment;
            }
            if (audioModelForAttachment(attachment)) {
                return attachment;
            }
        }
    } @catch (__unused NSException *exception) {
    }
    return nil;
}

static NSString *nativeTagCapabilityReason(id context) {
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        return @"Notes context is unavailable";
    }
    Class hashtagClass = NCClass(@"ICHashtag");
    if (!hashtagClass ||
        !NCClassResponds(
            hashtagClass,
            @selector(hashtagWithDisplayText:account:createIfNecessary:)) ||
        !NCClassResponds(
            hashtagClass,
            @selector(standardizedHashtagRepresentationForDisplayText:))) {
        return @"ICHashtag canonical factory is unavailable";
    }
    NSEntityDescription *hashtagEntity = [NSEntityDescription
        entityForName:@"ICHashtag"
        inManagedObjectContext:(NSManagedObjectContext *)context];
    if (!hashtagEntity.attributesByName[@"displayText"] ||
        !hashtagEntity.attributesByName[@"standardizedContent"] ||
        !hashtagEntity.relationshipsByName[@"account"]) {
        return @"ICHashtag canonical metadata is unavailable";
    }
    NSEntityDescription *inlineEntity = [NSEntityDescription
        entityForName:@"ICInlineAttachment"
        inManagedObjectContext:(NSManagedObjectContext *)context];
    NSDictionary *inlineAttributes = inlineEntity.attributesByName;
    NSDictionary *inlineRelationships = inlineEntity.relationshipsByName;
    for (NSString *key in @[
        @"identifier", @"typeUTI", @"altText", @"tokenContentIdentifier"
    ]) {
        if (!inlineAttributes[key]) {
            return @"ICInlineAttachment entity is unavailable";
        }
    }
    if (!inlineRelationships[@"note"] || !inlineRelationships[@"account"]) {
        return @"ICInlineAttachment entity is unavailable";
    }
    Class inlineClass = NCClass(@"ICInlineAttachment");
    if (!NCClassResponds(
            inlineClass,
            @selector(newHashtagAttachmentWithIdentifier:forHashtag:note:parentAttachment:))) {
        return @"ICInlineAttachment hashtag factory is unavailable";
    }
    Class mergeableClass = NCClass(@"ICTTMergeableAttributedString");
    if (!mergeableClass ||
        ![mergeableClass instancesRespondToSelector:
            @selector(replaceCharactersInRange:withAttributedString:)] ||
        (![mergeableClass instancesRespondToSelector:@selector(attributedString)] &&
         ![mergeableClass instancesRespondToSelector:@selector(editsAttributedString)])) {
        mergeableClass = NCClass(@"ICTTMergeableString");
    }
    if (!mergeableClass ||
        ![mergeableClass instancesRespondToSelector:
            @selector(replaceCharactersInRange:withAttributedString:)] ||
        (![mergeableClass instancesRespondToSelector:@selector(attributedString)] &&
         ![mergeableClass instancesRespondToSelector:@selector(editsAttributedString)])) {
        return @"Notes mergeable-string tag APIs are unavailable";
    }
    Class ttClass = NCClass(@"ICTTAttachment");
    if (!ttClass ||
        ![ttClass instancesRespondToSelector:@selector(init)] ||
        ![ttClass instancesRespondToSelector:@selector(setAttachmentIdentifier:)] ||
        ![ttClass instancesRespondToSelector:@selector(setAttachmentUTI:)]) {
        return @"ICTTAttachment glyph APIs are unavailable";
    }
    Class noteClass = NCClass(@"ICNote");
    if (!noteClass ||
        ![noteClass instancesRespondToSelector:@selector(mergeableString)] ||
        ![noteClass instancesRespondToSelector:@selector(beginEditing)] ||
        ![noteClass instancesRespondToSelector:@selector(endEditing)]) {
        return @"ICNote tag editing APIs are unavailable";
    }
    Class selectionClass = NCClass(@"ICTagSelection");
    if (!selectionClass ||
        ![selectionClass instancesRespondToSelector:
            @selector(initWithManagedObjectContext:includedObjectIDs:)] ||
        ![selectionClass instancesRespondToSelector:
            @selector(setAccountObjectIDURL:)] ||
        ![selectionClass instancesRespondToSelector:@selector(isValid)] ||
        ![selectionClass instancesRespondToSelector:@selector(isEmpty)]) {
        return @"ICTagSelection verification APIs are unavailable";
    }
    Class queryClass = NCClass(@"ICQueryObjC");
    if (!NCClassResponds(
            queryClass,
            @selector(objc_queryForNotesMatchingTagSelection:)) ||
        ![queryClass instancesRespondToSelector:@selector(predicate)]) {
        return @"ICQueryObjC tag verification APIs are unavailable";
    }
    Class resultsClass = NCClass(@"ICQueryResultsControllerObjC");
    if (!resultsClass ||
        ![resultsClass instancesRespondToSelector:
            @selector(initWithManagedObjectContext:query:)] ||
        ![resultsClass instancesRespondToSelector:@selector(performFetch)]) {
        return @"ICQueryResultsControllerObjC tag verification APIs are unavailable";
    }
    return nil;
}

static NSString *smartFolderCapabilityReason(id context) {
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        return @"Notes context is unavailable";
    }
    Class folderClass = NCClass(@"ICFolder");
    NSEntityDescription *folderEntity = [NSEntityDescription
        entityForName:@"ICFolder"
        inManagedObjectContext:(NSManagedObjectContext *)context];
    if (!folderClass || !folderEntity) {
        return @"ICFolder entity is unavailable";
    }
    if (!NCClassResponds(folderClass, @selector(newFolderInAccount:)) ||
        !NCClassResponds(folderClass, @selector(newFolderInParentFolder:))) {
        return @"ICFolder smart-folder factories are unavailable";
    }
    if (![folderClass instancesRespondToSelector:@selector(setTitle:)] ||
        ![folderClass instancesRespondToSelector:@selector(setSmartFolderQueryJSON:)] ||
        ![folderClass instancesRespondToSelector:@selector(setSmartFolderQueryObjC:)] ||
        ![folderClass instancesRespondToSelector:@selector(setFolderType:)] ||
        ![folderClass instancesRespondToSelector:@selector(smartFolderQueryObjC)] ||
        ![folderClass instancesRespondToSelector:@selector(markForDeletion)]) {
        return @"ICFolder smart-folder mutation APIs are unavailable";
    }
    Class queryClass = NCClass(@"ICQueryObjC");
    if (!queryClass ||
        !NCClassResponds(
            queryClass,
            @selector(objc_queryForNotesMatchingFilterSelection:)) ||
        ![queryClass instancesRespondToSelector:@selector(canBeEdited)] ||
        ![queryClass instancesRespondToSelector:@selector(entityName)] ||
        ![queryClass instancesRespondToSelector:@selector(predicate)] ||
        ![queryClass instancesRespondToSelector:
            @selector(filterSelectionWithManagedObjectContext:account:)] ||
        ![queryClass instancesRespondToSelector:
            @selector(tagSelectionWithManagedObjectContext:)]) {
        return @"ICQuery smart-folder validation APIs are unavailable";
    }
    Class hashtagClass = NCClass(@"ICHashtag");
    if (!hashtagClass ||
        !NCClassResponds(
            hashtagClass,
            @selector(standardizedHashtagRepresentationForDisplayText:))) {
        return @"ICHashtag smart-folder resolution APIs are unavailable";
    }
    NSDictionary *attributes = folderEntity.attributesByName;
    for (NSString *key in @[
        @"identifier", @"title", @"smartFolderQueryJSON", @"folderType",
        @"markedForDeletion", @"dateForLastTitleModification",
        @"parentModificationDate"
    ]) {
        if (!attributes[key]) {
            return @"ICFolder smart-folder durability fields are unavailable";
        }
    }
    NSDictionary *relationships = folderEntity.relationshipsByName;
    if (!relationships[@"account"] ||
        (!relationships[@"parent"] && !relationships[@"parentFolder"])) {
        return @"ICFolder smart-folder destination relationships are unavailable";
    }
    Class noteClass = NCClass(@"ICNote");
    NSEntityDescription *noteEntity = [NSEntityDescription
        entityForName:@"ICNote"
        inManagedObjectContext:(NSManagedObjectContext *)context];
    NSString *noteFolderRelationship = NSStringFromSelector(@selector(folder));
    if (!noteClass || !noteEntity ||
        !noteEntity.relationshipsByName[noteFolderRelationship]) {
        return @"ICNote smart-folder emptiness relationships are unavailable";
    }
    return nil;
}

static void handleCapabilities(void) {
    BOOL frameworkLoaded = loadNotesSharedFramework() && NCClass(@"ICNoteContext") != Nil;
    BOOL contextInitialized = NO;
    NSString *errorText = nil;
    NSString *bootstrapPath = nil;
    id probeContext = nil;

    @try {
        if (frameworkLoaded) {
            NSString *localError = nil;
            probeContext = buildManagedObjectContext(&bootstrapPath, &localError);
            contextInitialized = probeContext != nil;
            errorText = localError;
        } else {
            const char *dlError = dlerror();
            errorText = dlError ? [NSString stringWithUTF8String:dlError] : @"NotesShared framework could not be loaded";
        }
    } @catch (NSException *exception) {
        contextInitialized = NO;
        errorText = exception.reason ?: exception.name ?: @"capabilities probe failed";
    }

    NSString *nativeTagsReason = nativeTagCapabilityReason(probeContext);
    NSString *smartFoldersReason = smartFolderCapabilityReason(probeContext);
    output(@{
        @"status": @"ok",
        @"frameworkLoaded": @(frameworkLoaded),
        @"contextInitialized": @(contextInitialized),
        @"bootstrapPath": bootstrapPath ?: [NSNull null],
        @"error": errorText ?: [NSNull null],
        @"nativeTags": @{
            @"available": @((BOOL)(nativeTagsReason == nil)),
            @"reason": nativeTagsReason ?: [NSNull null],
        },
        @"smartFolders": @{
            @"available": @((BOOL)(smartFoldersReason == nil)),
            @"reason": smartFoldersReason ?: [NSNull null],
        },
    });
}

static void handleCreateNote(NSDictionary *cmd, id context) {
    NSString *title = cmd[@"title"];
    if (![title isKindOfClass:[NSString class]] || title.length == 0) {
        failWithCode(@"invalid_request", @"title is required");
    }
    NSString *body = [cmd[@"body"] isKindOfClass:[NSString class]] ? cmd[@"body"] : @"";
    NSString *folderRef = [cmd[@"folder"] isKindOfClass:[NSString class]] ? cmd[@"folder"] : nil;
    NSString *accountRef = [cmd[@"account"] isKindOfClass:[NSString class]] ? cmd[@"account"] : nil;

    id folder = resolvePhysicalDestinationFolder(folderRef, accountRef, context);
    if (!folder) {
        failWithCode(@"invalid_request", @"Could not resolve target folder");
    }

    Class noteClass = NCClass(@"ICNote");
    id note = nil;
    @try {
        note = NCCall1(noteClass, @selector(newNoteWithoutIdentifierInFolder:), folder);
        if (!note) {
            note = NCCall1(noteClass, @selector(newEmptyNoteInFolder:), folder);
        }
    } @catch (NSException *exception) {
        failException(@"Could not create note", exception);
    }
    if (!note) {
        failWithCode(@"internal_error", @"ICNote factory returned nil");
    }

    setNotePlainContent(note, title, body);
    applyTitleStyleToFirstParagraph(note);
    stampNoteDates(note, YES);
    saveContext(context);
    output(@{
        @"status": @"created",
        @"identifier": objectIdentifier(note) ?: @"",
    });
}

static void handleSetPinned(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    id pinnedValue = cmd[@"pinned"];
    if (!NCIsJSONBoolean(pinnedValue)) {
        failWithCode(@"invalid_request", @"pinned must be a boolean");
    }
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    BOOL desired = [pinnedValue boolValue];
    BOOL changed = NO;
    BOOL persisted = NO;
    NSString *noteIdentifier = objectIdentifier(note);
    @try {
        if (!NCResponds(note, @selector(isPinned))) {
            failWithCode(@"internal_error", @"ICNote does not expose persisted pin state");
        }
        BOOL before = NCInstanceBOOL0(note, @selector(isPinned));
        if (before != desired) {
            if (NCResponds(note, @selector(setIsPinned:))) {
                NCInstanceVoidBOOL(note, @selector(setIsPinned:), desired);
            } else if (NCResponds(note, @selector(changePinStatusIfPossible))) {
                NCInstanceVoid0(note, @selector(changePinStatusIfPossible));
            } else {
                failWithCode(@"internal_error", @"ICNote does not support pinning");
            }
            changed = YES;
        }
        BOOL observed = NCInstanceBOOL0(note, @selector(isPinned));
        if (observed != desired) {
            failWithCode(@"verification_failed", @"Requested pin state did not persist in the native note object");
        }
        if (changed) {
            // isPinned is a synced ICNote attribute, but -setIsPinned: is a bare
            // primitive setter that never advances the cloud change count.
            bumpCloudChangeCount(note, @"notesctl set_pinned");
            saveContext(context);
        }
    } @catch (NSException *exception) {
        failException(@"Could not update pin state", exception);
    }
    NSString *verifyPath = nil;
    NSString *verifyError = nil;
    NSManagedObjectContext *verifyContext =
        buildManagedObjectContext(&verifyPath, &verifyError);
    id verifiedNote = verifyContext
        ? resolveNote(noteIdentifier, verifyContext)
        : nil;
    if (!verifiedNote || !NCResponds(verifiedNote, @selector(isPinned))) {
        failWithCode(
            @"verification_failed",
            verifyError ?: @"Could not read pin state from a fresh context"
        );
    }
    persisted = NCInstanceBOOL0(verifiedNote, @selector(isPinned));
    if (persisted != desired) {
        failWithCode(
            @"verification_failed",
            @"Requested pin state did not persist after save"
        );
    }
    output(@{
        @"status": changed ? @"updated" : @"ok",
        @"changed": @(changed),
        @"pinned": @(persisted),
    });
}

// Relocation uses the same attributed-content and attachment fingerprints as
// native compose, but not compose's rule that every payload be on this Mac. A
// move or trash changes the folder only: it never exports, recreates, or
// rewrites the note or its payloads, and verifyRelocation compares the whole
// snapshot before and after.
static NSString *editRevision(id, NSAttributedString *);
static void relocationRequireSafeNote(id);
static void relocationRequireUnshared(id);
static BOOL objectIsShared(id);
static NSString *editCanonicalJSONObjectDigest(id);
static NSDictionary *preservedAttachmentSnapshot(id, BOOL, NSString **);
static NSSet<NSString *> *composeEnlistPreservedAttachments(id, NSDictionary *, NSManagedObjectContext *, NSString **);
static NSDictionary *composeVerifyPreservedResult(NSString *, NSAttributedString *, NSDictionary *);

static NSDictionary *relocationSnapshot(id note, NSString *action, NSString *destination) {
    relocationRequireSafeNote(note);
    NSAttributedString *body = [mergeableAttributedStringContent(noteMergeableString(note)) copy];
    if (!body) {
        failWithCode(@"unsupported_note", @"Cannot inspect native attributed content for relocation");
    }
    NSString *error = nil;
    NSDictionary *attachments = preservedAttachmentSnapshot(note, NO, &error);
    if (!attachments) {
        failWithCode(@"unsupported_note", error ?: @"Cannot fingerprint the note's attachments");
    }
    NSString *bodyRevision = editRevision(note, body);
    if (!bodyRevision.length) {
        failWithCode(@"internal_error", @"Cannot compute relocation revision");
    }
    NSString *digest = editCanonicalJSONObjectDigest(@{
        @"action": action, @"destination": destination ?: @"",
        @"revision": bodyRevision, @"attachments": attachments,
        @"accountIdentifier": objectIdentifier(noteAccount(note)) ?: @"",
    });
    if (!digest.length) {
        failWithCode(@"internal_error", @"Cannot fingerprint relocation plan");
    }
    return @{
        @"revisionBefore": [@"relocation-v1:" stringByAppendingString:digest],
        @"body": body, @"attachments": attachments,
        @"accountIdentifier": objectIdentifier(noteAccount(note)) ?: @"",
        @"folderIdentifier": objectIdentifier(NCInstance0(note, @selector(folder))) ?: @"",
    };
}

static void enlistRelocation(id note, id destination, NSDictionary *snapshot, id context) {
    NSString *error = nil;
    if (!composeEnlistPreservedAttachments(note, snapshot[@"attachments"], context, &error)) {
        failWithCode(@"unsupported_note", error ?: @"Cannot lock the attachment snapshot");
    }
    NSMutableArray *objects = [NSMutableArray arrayWithArray:gScopeGuardObjects ?: @[]];
    for (id object in @[note, destination ?: [NSNull null]]) {
        if ([object isKindOfClass:[NSManagedObject class]] && ![objects containsObject:object]) {
            [objects addObject:object];
        }
    }
    gScopeGuardActive = YES;
    gScopeGuardSaveConflictCode = @"revision_conflict";
    gScopeGuardObjects = [objects copy];
}

static NSString *editAttributedDigest(NSAttributedString *);

static NSDictionary *verifyRelocation(NSString *identifier, NSString *destination, NSDictionary *snapshot, BOOL committed) {
    @try {
        NSString *contextPath = nil;
        NSString *error = nil;
        id verify = buildManagedObjectContext(&contextPath, &error);
        id note = verify ? resolveNote(identifier, verify) : nil;
        id folder = note ? NCInstance0(note, @selector(folder)) : nil;
        NSString *actualFolder = objectIdentifier(folder);
        NSAttributedString *body = note ? mergeableAttributedStringContent(noteMergeableString(note)) : nil;
        NSDictionary *attachments = note ? preservedAttachmentSnapshot(note, NO, &error) : nil;
        NSMutableDictionary *expectedAttachments = [snapshot[@"attachments"] mutableCopy];
        if (folderIsTrash(folder) && attachments) {
            // Notes hides this derived view in trash. The authoritative ordered
            // relationships, record identities, and payload hashes stay exact.
            NSMutableDictionary *expectedRelations = [expectedAttachments[@"relationships"] mutableCopy];
            NSArray *visible = attachments[@"relationships"][@"visibleAttachments"];
            if ([visible isKindOfClass:[NSArray class]] && visible.count == 0) {
                expectedRelations[@"visibleAttachments"] = @[];
                expectedAttachments[@"relationships"] = expectedRelations;
            }
        }
        NSString *expectedDigest = editAttributedDigest(snapshot[@"body"]);
        NSString *actualDigest = body ? editAttributedDigest(body) : nil;
        if (!note || objectMarkedForDeletion(note) ||
            ![actualFolder isEqualToString:destination] ||
            !expectedDigest.length || ![actualDigest isEqualToString:expectedDigest] ||
            !attachments || ![attachments isEqual:expectedAttachments] ||
            ![objectIdentifier(noteAccount(note)) isEqual:snapshot[@"accountIdentifier"]]) {
            output(@{ @"status": @"error", @"code": committed ? @"verification_failed" : @"revision_conflict",
                      @"message": error ?: @"Native relocation did not preserve the requested content, attachments, account, and location",
                      @"identifier": identifier, @"committed": @(committed), @"indeterminate": @(committed) });
            exit(1);
        }
        return @{ @"persisted": @YES, @"attachmentsPreserved": @YES,
                  @"folderIdentifier": actualFolder, @"locationVerified": @YES,
                  @"attachmentSnapshotDigest": editCanonicalJSONObjectDigest(attachments) };
    } @catch (NSException *exception) {
        output(@{ @"status": @"error", @"code": committed ? @"verification_failed" : @"revision_conflict",
                  @"message": exception.reason ?: @"Native relocation readback failed",
                  @"identifier": identifier, @"committed": @(committed), @"indeterminate": @(committed) });
        exit(1);
    }
}

static void handleMoveNote(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    NSString *folderRef = cmd[@"folder"];
    if (![identifier isKindOfClass:[NSString class]] || !identifier.length ||
        ![folderRef isKindOfClass:[NSString class]] || !folderRef.length) {
        failWithCode(@"invalid_request", @"identifier and folder are required");
    }
    if (cmd[@"dryRun"] != nil && !NCIsJSONBoolean(cmd[@"dryRun"])) {
        failWithCode(@"invalid_request", @"dryRun must be a boolean");
    }
    if (cmd[@"ifRevision"] != nil && (![cmd[@"ifRevision"] isKindOfClass:[NSString class]] || ![cmd[@"ifRevision"] length])) {
        failWithCode(@"invalid_request", @"ifRevision must be a non-empty string");
    }
    BOOL dryRun = [cmd[@"dryRun"] boolValue];
    NSString *ifRevision = cmd[@"ifRevision"];
    id note = resolveNote(identifier, context);
    id folder = resolvePhysicalDestinationFolder(folderRef, nil, context);
    if (!note || !folder) {
        failWithCode(@"invalid_request", @"Note or target folder not found");
    }
    // Every native move, reviewed or not, stays clear of sharing: a shared
    // note cannot leave its place, and no note can enter a shared folder.
    relocationRequireUnshared(note);
    if (objectIsShared(folder)) {
        failWithCode(
            @"unsupported_note",
            @"Cannot move a note into a shared folder; do that in Notes"
        );
    }
    NSString *destination = objectIdentifier(folder);
    // Notes moves a note to another account by copying it. A raw setFolder:
    // across accounts would leave the note's account, sync zone, and folder
    // in disagreement, so every native move, reviewed or not, stays inside
    // the note's own account. The account is read before the move so the
    // verification below compares against where the note started.
    id sourceAccount = noteAccount(note);
    if (!managedObjectsRepresentSameRecord(sourceAccount, folderAccount(folder))) {
        failWithCode(
            @"unsupported_note",
            @"Native moves require a destination in the same account; move the note in Notes.app to change accounts"
        );
    }
    NSString *sourceAccountIdentifier = objectIdentifier(sourceAccount);
    NSDictionary *snapshot = (dryRun || ifRevision.length)
        ? relocationSnapshot(note, @"move_note", destination) : nil;
    if (ifRevision.length && ![ifRevision isEqualToString:snapshot[@"revisionBefore"]]) {
        failWithCode(@"revision_conflict", @"Note, attachment payload, or destination changed since the move plan");
    }
    if (dryRun) {
        output(@{
            @"status": @"planned", @"dryRun": @YES, @"identifier": identifier,
            @"revisionBefore": snapshot[@"revisionBefore"],
            @"folderIdentifier": snapshot[@"folderIdentifier"],
            @"destinationFolderIdentifier": destination,
            @"wouldMove": @((BOOL)![snapshot[@"folderIdentifier"] isEqualToString:destination]),
        });
        return;
    }
    if (snapshot && [snapshot[@"folderIdentifier"] isEqualToString:destination]) {
        NSMutableDictionary *receipt = [verifyRelocation(identifier, destination, snapshot, NO) mutableCopy];
        receipt[@"status"] = @"ok";
        receipt[@"identifier"] = identifier;
        receipt[@"changed"] = @NO;
        receipt[@"committed"] = @NO;
        receipt[@"revisionBefore"] = snapshot[@"revisionBefore"];
        output(receipt);
        return;
    }
    if (snapshot) { enlistRelocation(note, folder, snapshot, context); }
    BOOL folderStamped = NO;
    @try {
        if (!NCResponds(note, @selector(setFolder:))) {
            failWithCode(@"internal_error", @"ICNote does not support setFolder:");
        }
        NCInstanceVoid1(note, @selector(setFolder:), folder);
        folderStamped = stampNoteFolderReference(note);
        bumpCloudChangeCount(note, @"notesctl move_note");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not move note", exception);
    }
    NSMutableDictionary *response = [@{
        @"status": @"updated", @"identifier": identifier,
        @"folderDurability": folderStamped ? @"stamped" : @"unverified",
    } mutableCopy];
    if (snapshot) {
        [response addEntriesFromDictionary:verifyRelocation(identifier, destination, snapshot, YES)];
        response[@"revisionBefore"] = snapshot[@"revisionBefore"];
        response[@"committed"] = @YES;
    } else {
        NSDictionary *verified = verifyFreshNoteDestination(identifier, destination, sourceAccountIdentifier);
        if (verified[@"error"]) {
            output(@{ @"status": @"error", @"code": @"verification_failed",
                      @"message": verified[@"error"], @"identifier": identifier,
                      @"committed": @YES, @"indeterminate": @YES });
            exit(1);
        }
        [response addEntriesFromDictionary:verified];
    }
    output(response);
}

// Delete uses the same revision token as edit_note. The declarations live here
// because the edit machinery is defined later in this file, while the trash
// handler intentionally stays beside the other basic note mutations.
static void editRejectUnknownKeys(
    NSDictionary *object,
    NSSet<NSString *> *allowed,
    NSString *where
);
static BOOL editJSONNumberIsInteger(id value, NSInteger minimum, NSInteger maximum);
static NSString *editRevision(id note, NSAttributedString *snapshot);
static id editValueForKey(id object, NSString *key);
static NSString *attachmentIdentifierFromTTAttachment(id attachment);
static NSString *attachmentUTIFromTTAttachment(id attachment);
static id inlineAttachmentForIdentifier(id note, NSString *inlineId);
static void editCleanupInsertedObjects(NSManagedObjectContext *moc);
static BOOL editSaveOnce(NSManagedObjectContext *moc, NSError **errorOut);
static NSString *editAttributedDigest(NSAttributedString *snapshot);
static NSString *editCanonicalJSONObjectDigest(id object);
static NSSet<NSString *> *editDirtyAttachmentObjectURIs(NSManagedObjectContext *moc);
static NSDictionary *composePreservedAttachmentSnapshot(id, NSString **);
static NSSet<NSString *> *composeEnlistPreservedAttachments(
    id, NSDictionary *, NSManagedObjectContext *, NSString **
);
static NSDictionary *composeVerifyPreservedResult(
    NSString *, NSAttributedString *, NSDictionary *
);

// Quick Notes are ordinary ICNote rows with an additional native
// isSystemPaper bit.  Copying a note and deleting the source must prove this bit at the
// same native boundary as the revision comparison: a Python read performed a
// moment earlier cannot stop the destination from being reclassified before
// the source is trashed.  Fail closed if this build cannot expose the bit.
static BOOL noteSystemPaperState(id note, BOOL *known) {
    if (known) {
        *known = NO;
    }
    if (!note) {
        return NO;
    }
    @try {
        if (NCResponds(note, @selector(isSystemPaper))) {
            if (known) {
                *known = YES;
            }
            return NCInstanceBOOL0(note, @selector(isSystemPaper));
        }
    } @catch (__unused NSException *exception) {
    }
    @try {
        id value = [note valueForKey:@"isSystemPaper"];
        if ([value respondsToSelector:@selector(boolValue)]) {
            if (known) {
                *known = YES;
            }
            return [value boolValue];
        }
    } @catch (__unused NSException *exception) {
    }
    return NO;
}

static BOOL requireNonSystemPaperNote(id note, NSString *role) {
    BOOL known = NO;
    BOOL isSystemPaper = noteSystemPaperState(note, &known);
    if (!known) {
        failWithCode(
            @"unsupported_note",
            [NSString stringWithFormat:
                @"Cannot verify %@ Quick Notes classification on this NotesShared build",
                role.length ? role : @"note"]
        );
    }
    if (isSystemPaper) {
        failWithCode(
            @"unsupported_note",
            [NSString stringWithFormat:@"Cannot modify %@ because it is a Quick Note",
                                       role.length ? role : @"note"]
        );
    }
    return isSystemPaper;
}

// Inline text attachments (hashtags, mentions, note links, divider lines) are
// semantic tokens whose whole payload is a small ICInlineAttachment record:
// its UTI, alt text, and token content identifier. That record is fingerprinted
// by editRevision, so a note carrying only such tokens is revision-provable.
static NSString * const kInlineTextAttachmentUTIPrefix = @"com.apple.notes.inlinetextattachment.";

static BOOL guardedUTIIsInlineToken(NSString *uti) {
    return [uti isKindOfClass:[NSString class]] &&
        [[uti lowercaseString] hasPrefix:kInlineTextAttachmentUTIPrefix];
}

static id guardedInlineAttachmentRecord(id note, NSString *identifier) {
    if (!identifier.length) {
        return nil;
    }
    id record = inlineAttachmentForIdentifier(note, identifier);
    if (record) {
        return record;
    }
    NSManagedObjectContext *moc = [note isKindOfClass:[NSManagedObject class]]
        ? [(NSManagedObject *)note managedObjectContext]
        : nil;
    if (!moc) {
        return nil;
    }
    @try {
        return fetchByIdentifier(moc, @"ICInlineAttachment", identifier);
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static NSDictionary *editInlineRecordFingerprint(id record) {
    NSMutableDictionary *entry = [NSMutableDictionary dictionary];
    for (NSString *key in @[@"identifier", @"typeUTI", @"altText", @"tokenContentIdentifier"]) {
        id fieldValue = editValueForKey(record, key);
        if ([fieldValue isKindOfClass:[NSString class]]) {
            entry[key] = fieldValue;
        }
    }
    if (objectMarkedForDeletion(record)) {
        entry[@"markedForDeletion"] = @YES;
    }
    return entry;
}

// Every ICInlineAttachment record the note owns, glyph or not, sorted by
// identifier. A record that gains or loses a glyph, or appears without one,
// changes the revision even though the attributed string alone would not.
static NSArray<NSDictionary *> *editInlineRecordFingerprints(id note) {
    NSMutableArray<NSDictionary *> *records = [NSMutableArray array];
    id inlineSet = nil;
    @try { inlineSet = [note valueForKey:@"inlineAttachments"]; } @catch (__unused NSException *e) {}
    NSArray *inlines = [inlineSet respondsToSelector:@selector(allObjects)] ? [inlineSet allObjects] : nil;
    for (id record in inlines) {
        [records addObject:editInlineRecordFingerprint(record)];
    }
    [records sortUsingComparator:^NSComparisonResult(NSDictionary *left, NSDictionary *right) {
        return [(left[@"identifier"] ?: @"") compare:(right[@"identifier"] ?: @"")];
    }];
    return records;
}

static BOOL editRangeContainsInlineToken(NSAttributedString *snapshot, NSRange range) {
    __block BOOL found = NO;
    if (!snapshot.length || range.length == 0 || NSMaxRange(range) > snapshot.length) {
        return NO;
    }
    [snapshot enumerateAttribute:@"NSAttachment"
                         inRange:range
                         options:0
                      usingBlock:^(id value, __unused NSRange glyphRange, BOOL *stop) {
        if (value && guardedUTIIsInlineToken(attachmentUTIFromTTAttachment(value))) {
            found = YES;
            *stop = YES;
        }
    }];
    return found;
}

// One fingerprint entry per inline token glyph, in body order. A token whose
// backing record is missing is recorded as such rather than skipped, so the
// digest still changes when the record appears or disappears.
static NSArray<NSDictionary *> *editInlineTokenFingerprints(id note, NSAttributedString *snapshot) {
    NSMutableArray<NSDictionary *> *tokens = [NSMutableArray array];
    if (!snapshot.length) {
        return tokens;
    }
    [snapshot enumerateAttribute:@"NSAttachment"
                         inRange:NSMakeRange(0, snapshot.length)
                         options:0
                      usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
        if (!value) {
            return;
        }
        NSString *uti = attachmentUTIFromTTAttachment(value);
        if (!guardedUTIIsInlineToken(uti)) {
            return;
        }
        NSString *identifier = attachmentIdentifierFromTTAttachment(value) ?: @"";
        NSMutableDictionary *entry = [NSMutableDictionary dictionaryWithDictionary:@{
            @"location": @(range.location),
            @"identifier": identifier,
            @"uti": uti ?: @"",
        }];
        id record = guardedInlineAttachmentRecord(note, identifier);
        if (!record) {
            entry[@"missing"] = @YES;
        } else {
            [entry addEntriesFromDictionary:editInlineRecordFingerprint(record)];
            entry[@"identifier"] = identifier;
        }
        [tokens addObject:entry];
    }];
    return tokens;
}

// The attributed-string revision can prove the identity and placement of an
// attachment glyph, but it cannot prove the bytes or all of the CloudKit/media
// children behind that glyph. Accepting a payload-bearing attachment in a
// revision-guarded delete, compose, or edit would turn an incomplete
// fingerprint into a false safety precondition. Refuse the workflow until
// every supported attachment family can be fingerprinted. Inline text tokens
// are the exception: their whole payload is fingerprinted (see
// editInlineTokenFingerprints), and every token must have its backing record.
static void requireAttachmentFreeGuardedNote(
    id note,
    NSAttributedString *snapshot
) {
    __block BOOL hasAttachmentGlyph = NO;
    __block BOOL hasOrphanInlineToken = NO;
    if (snapshot.length) {
        [snapshot enumerateAttribute:@"NSAttachment"
                             inRange:NSMakeRange(0, snapshot.length)
                             options:0
                          usingBlock:^(id value,
                                       __unused NSRange range,
                                       BOOL *stop) {
            if (!value) {
                return;
            }
            if (guardedUTIIsInlineToken(attachmentUTIFromTTAttachment(value))) {
                NSString *identifier = attachmentIdentifierFromTTAttachment(value);
                id record = guardedInlineAttachmentRecord(note, identifier);
                if (!record || objectMarkedForDeletion(record)) {
                    hasOrphanInlineToken = YES;
                    *stop = YES;
                }
                return;
            }
            hasAttachmentGlyph = YES;
            *stop = YES;
        }];
    }
    if (hasAttachmentGlyph) {
        failWithCode(
            @"unsupported_note",
            @"Revision-guarded workflows require attachment-free notes because attachment payload bytes are not fingerprinted"
        );
    }
    if (hasOrphanInlineToken) {
        failWithCode(
            @"unsupported_note",
            @"Cannot verify an inline tag, mention, link, or divider token: its native record is missing"
        );
    }

    NSString *unverifiable = @"Cannot verify that the guarded note is attachment-free";
    BOOL inspectedRelationship = NO;
    for (NSString *selectorName in @[@"attachmentsInOrder", @"visibleAttachments"]) {
        SEL selector = NSSelectorFromString(selectorName);
        if (!NCResponds(note, selector)) {
            continue;
        }
        inspectedRelationship = YES;
        id attachments = nil;
        @try {
            attachments = NCInstance0(note, selector);
        } @catch (__unused NSException *exception) {
            failWithCode(@"unsupported_note", unverifiable);
        }
        if (attachments && ![attachments respondsToSelector:@selector(count)]) {
            failWithCode(@"unsupported_note", unverifiable);
        }
        if ([attachments count] == 0) {
            continue;
        }
        if (![attachments conformsToProtocol:@protocol(NSFastEnumeration)]) {
            failWithCode(@"unsupported_note", unverifiable);
        }
        for (id attachment in attachments) {
            NSString *uti = nil;
            @try {
                uti = NCInstance0(attachment, @selector(typeUTI));
            } @catch (__unused NSException *exception) {
                uti = nil;
            }
            if (!guardedUTIIsInlineToken(uti)) {
                failWithCode(
                    @"unsupported_note",
                    @"Revision-guarded workflows require attachment-free notes because attachment payload bytes are not fingerprinted"
                );
            }
        }
    }
    if (!inspectedRelationship) {
        failWithCode(@"unsupported_note", unverifiable);
    }
}

static NSString *deleteNoteRevision(id note) {
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *liveContent = mergeableAttributedStringContent(mergeable);
    if (!mergeable || !liveContent) {
        failWithCode(
            @"cloud_incomplete",
            @"Note has no complete native attributed content for a revision-guarded delete"
        );
    }
    requireAttachmentFreeGuardedNote(note, liveContent);
    NSString *revision = editRevision(note, [liveContent copy]);
    if (!revision.length) {
        failWithCode(@"internal_error", @"Could not compute native delete revision");
    }
    return revision;
}

static void handleDeleteNote(NSDictionary *cmd, id context) {
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"identifier", @"dryRun", @"ifRevision",
            @"guardIdentifier", @"ifGuardRevision", @"scopeGuard",
            @"ifFolderIdentifier", @"preserveAttachments",
        ]],
        @"delete_note request"
    );
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    id dryRunValue = cmd[@"dryRun"];
    if (dryRunValue != nil && !NCIsJSONBoolean(dryRunValue)) {
        failWithCode(@"invalid_request", @"dryRun must be a boolean");
    }
    BOOL dryRun = [dryRunValue respondsToSelector:@selector(boolValue)]
        ? [dryRunValue boolValue]
        : NO;
    id ifRevisionValue = cmd[@"ifRevision"];
    if (ifRevisionValue != nil && ![ifRevisionValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"ifRevision must be a string");
    }
    NSString *ifRevision = [ifRevisionValue isKindOfClass:[NSString class]]
        ? ifRevisionValue
        : nil;
    if (ifRevisionValue != nil && !ifRevision.length) {
        failWithCode(@"invalid_request", @"ifRevision must not be empty");
    }
    id guardIdentifierValue = cmd[@"guardIdentifier"];
    if (guardIdentifierValue != nil &&
        ![guardIdentifierValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"guardIdentifier must be a string");
    }
    NSString *guardIdentifier = [guardIdentifierValue isKindOfClass:[NSString class]]
        ? guardIdentifierValue
        : nil;
    if (guardIdentifierValue != nil && !guardIdentifier.length) {
        failWithCode(@"invalid_request", @"guardIdentifier must not be empty");
    }
    id ifGuardRevisionValue = cmd[@"ifGuardRevision"];
    if (ifGuardRevisionValue != nil &&
        ![ifGuardRevisionValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"ifGuardRevision must be a string");
    }
    NSString *ifGuardRevision = [ifGuardRevisionValue isKindOfClass:[NSString class]]
        ? ifGuardRevisionValue
        : nil;
    if (ifGuardRevisionValue != nil && !ifGuardRevision.length) {
        failWithCode(@"invalid_request", @"ifGuardRevision must not be empty");
    }
    if (ifGuardRevision.length && !guardIdentifier.length) {
        failWithCode(@"invalid_request", @"ifGuardRevision requires guardIdentifier");
    }
    if (guardIdentifier.length && [guardIdentifier isEqualToString:identifier]) {
        failWithCode(@"invalid_request", @"guardIdentifier must identify a different note");
    }
    if (guardIdentifier.length && !dryRun &&
        (!ifRevision.length || !ifGuardRevision.length)) {
        failWithCode(
            @"invalid_request",
            @"guarded delete apply requires both ifRevision and ifGuardRevision"
        );
    }
    if (ifGuardRevision.length && dryRun) {
        failWithCode(@"invalid_request", @"ifGuardRevision is apply-only; remove dryRun");
    }
    if (cmd[@"preserveAttachments"] != nil && !NCIsJSONBoolean(cmd[@"preserveAttachments"])) {
        failWithCode(@"invalid_request", @"preserveAttachments must be a boolean");
    }
    BOOL preserveAttachments = [cmd[@"preserveAttachments"] boolValue];
    if (preserveAttachments && !dryRun && !ifRevision.length) {
        failWithCode(@"invalid_request", @"Attachment-preserving deletion requires a reviewed revision");
    }
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }

    id guardNote = nil;
    if (guardIdentifier.length) {
        guardNote = resolveNote(guardIdentifier, context);
        if (!guardNote) {
            failWithCode(@"invalid_request", @"Guard note not found");
        }
    }

    // Keep the historical unguarded delete surface intact, except that no
    // delete touches a shared note. A caller that asks for a revision proof
    // also gets edit_note's locked and cloud-complete safety boundary at both
    // plan and apply time.
    relocationRequireUnshared(note);
    if (dryRun || ifRevision.length) {
        relocationRequireSafeNote(note);
    }
    if (guardNote) {
        relocationRequireSafeNote(guardNote);
        requireNonSystemPaperNote(guardNote, @"guard note");
    }

    // This is the compare-and-swap point. Nothing above mutates the note. The
    // purge-flag repair, trash reparent, CloudKit stamps and save all follow the
    // comparison, so revision_conflict guarantees a zero-mutation failure.
    NSDictionary *relocation = preserveAttachments ? relocationSnapshot(note, @"delete_note", nil) : nil;
    NSString *revisionBefore = nil;
    if (dryRun || ifRevision.length) {
        revisionBefore = relocation ? relocation[@"revisionBefore"] : deleteNoteRevision(note);
    }
    NSString *guardRevisionBefore = guardNote ? deleteNoteRevision(guardNote) : nil;
    if (ifRevision.length && ![ifRevision isEqualToString:revisionBefore]) {
        failWithCode(@"revision_conflict", @"Note revision changed before delete");
    }
    if (ifGuardRevision.length &&
        ![ifGuardRevision isEqualToString:guardRevisionBefore]) {
        failWithCode(@"revision_conflict", @"Guard note revision changed before delete");
    }
    if (dryRun) {
        id folder = NCInstance0(note, @selector(folder));
        NSMutableDictionary *plan = [@{
            @"status": @"planned",
            @"dryRun": @YES,
            @"identifier": objectIdentifier(note) ?: identifier,
            @"revisionBefore": revisionBefore,
            @"wouldTrash": @((BOOL)!folderIsTrash(folder)),
        } mutableCopy];
        plan[@"folderIdentifier"] = objectIdentifier(folder) ?: @"";
        if (relocation) { plan[@"preserveAttachments"] = @YES; }
        if (guardNote) {
            plan[@"guardIdentifier"] = objectIdentifier(guardNote) ?: guardIdentifier;
            plan[@"guardRevisionBefore"] = guardRevisionBefore;
        }
        output(plan);
        return;
    }

    // A revision-guarded delete must keep every inspected note in the
    // optimistic-locking save set. This closes the gap between the final
    // revision comparison above and the single trash-move save below.
    if (ifRevision.length && !gScopeGuardActive) {
        NSMutableArray<NSManagedObject *> *revisionObjects = [NSMutableArray array];
        for (id object in @[note, guardNote ?: [NSNull null]]) {
            if ([object isKindOfClass:[NSManagedObject class]]) {
                [revisionObjects addObject:object];
            }
        }
        gScopeGuardActive = YES;
        gScopeGuardSaveConflictCode = @"revision_conflict";
        gScopeGuardObjects = [revisionObjects copy];
    }

    // A note in Recently Deleted that Notes has already marked for purge is
    // leaving on schedule. Clearing the flag and restamping would bring it
    // back for another 30 days, so the repair below is only for a flag found
    // outside the trash. (Guarded deletes refuse trashed notes earlier.)
    if (objectMarkedForDeletion(note) && folderIsTrash(NCInstance0(note, @selector(folder)))) {
        output(@{
            @"status": @"deleted",
            @"trashed": @YES,
            @"changed": @NO,
            @"repairedPurgeFlag": @NO,
            @"pushScheduled": @(gCloudPushScheduled),
            @"pushState": cloudPushStateString(),
        });
        return;
    }

    if (relocation) {
        enlistRelocation(note, trashFolderForNote(note), relocation, context);
    }

    // Deleting a note in Notes means moving it to the account's Recently
    // Deleted folder with the purge flag left CLEAR. -markForDeletion is a
    // different operation: it is the *permanent* purge flag that
    // +[ICNoteContext markOldTrashedNotesForDeletionInContext:] sets when a
    // note's 30-day trash lifetime expires, and +[ICNote deleteNote:] is
    // markForDeletion plus destroying every attachment. This handler used to
    // call markForDeletion and nothing else: no reparent, no folder stamp, no
    // change-count bump. The note vanished locally and stayed on every other
    // device. Raw-store evidence from the live store: 45 of the 57 notes in
    // Recently Deleted have markedForDeletion == 0 and
    // currentLocalVersion == latestVersionSyncedToCloud (pushed), while every
    // note this helper "deleted" sat in its original folder with
    // markedForDeletion == 1 and currentLocalVersion permanently ahead of
    // latestVersionSyncedToCloud — dirty and never pushed, for hours.
    //
    // So do the trash move, and only the trash move.
    BOOL trashed = NO;
    BOOL folderStamped = NO;
    BOOL repaired = NO;
    @try {
        // Repair vehicle: a note stranded by the old code is already marked for
        // deletion, and -markForDeletion early-returns when the flag is already
        // set, so a plain re-delete would be a complete no-op. Clear the purge
        // flag first, then trash the note properly. This is what turns
        // "delete it again" into a fix rather than a second failure.
        if (objectMarkedForDeletion(note)) {
            if (!NCResponds(note, @selector(unmarkForDeletion))) {
                failWithCode(@"internal_error",
                             @"Note is marked for deletion and ICNote does not support unmarkForDeletion");
            }
            NCInstanceVoid0(note, @selector(unmarkForDeletion));
            repaired = YES;
        }

        id trash = trashFolderForNote(note);
        if (!trash) {
            failWithCode(@"internal_error", @"Could not resolve the account's Recently Deleted folder");
        }
        if (!NCResponds(note, @selector(setFolder:))) {
            failWithCode(@"internal_error", @"ICNote does not support setFolder:");
        }
        if (!folderIsTrash(NCInstance0(note, @selector(folder))) &&
            NCResponds(note, @selector(notifyAttachmentsNoteWillMoveToRecentlyDeletedFolder))) {
            NCInstanceVoid0(note, @selector(notifyAttachmentsNoteWillMoveToRecentlyDeletedFolder));
        }
        NCInstanceVoid1(note, @selector(setFolder:), trash);
        trashed = folderIsTrash(NCInstance0(note, @selector(folder)));

        // -setFolder: leaves folderModificationDate alone, exactly as in
        // handleMoveNote. For a trashed note that timestamp is doing double
        // duty: it is the CloudKit last-writer-wins stamp for the folder
        // reference *and* the 30-day trash clock that
        // +markOldTrashedNotesForDeletionInContext: compares against.
        folderStamped = stampNoteFolderReference(note);

        // -setFolder: does not bump the change count either, and nothing else
        // in this path does. Without the bump
        // -hasSuccessfullyPushedLatestVersionToCloud stays true, so
        // -needsToBePushedToCloud returns NO and the deletion never uploads.
        // Bump unconditionally so a repair run always dirties and saves.
        bumpCloudChangeCount(note, @"notesctl delete_note");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not delete note", exception);
    }

    // "trashed" NO means the note is not in Recently Deleted, so the deletion
    // will not reach other devices.
    NSMutableDictionary *response = [@{
        @"status": @"deleted",
        @"trashed": @(trashed),
        @"syncDurability": (trashed && folderStamped) ? @"stamped" : @"unverified",
        @"repairedPurgeFlag": @(repaired),
    } mutableCopy];
    if (revisionBefore.length) {
        response[@"revisionBefore"] = revisionBefore;
    }
    if (guardRevisionBefore.length) {
        response[@"guardIdentifier"] = objectIdentifier(guardNote) ?: guardIdentifier;
        response[@"guardRevisionBefore"] = guardRevisionBefore;
    }
    if (relocation) {
        NSString *trashIdentifier = objectIdentifier(trashFolderForNote(note));
        [response addEntriesFromDictionary:verifyRelocation(identifier, trashIdentifier, relocation, YES)];
        response[@"committed"] = @YES;
    }
    output(response);
}

static NSArray *activeFoldersWithExactTitleInAccount(
    NSString *title, id account, NSString *parentIdentifier, id context
);

// Creates one folder. A name a sibling already has is refused, so a retried
// create never leaves two folders that every later --folder <name> finds ambiguous.
static void handleCreateFolder(NSDictionary *cmd, id context) {
    NSString *title = cmd[@"title"];
    if (![title isKindOfClass:[NSString class]] || title.length == 0) {
        failWithCode(@"invalid_request", @"title is required");
    }
    NSString *parentRef = [cmd[@"parent"] isKindOfClass:[NSString class]] ? cmd[@"parent"] : nil;
    NSString *accountRef = [cmd[@"account"] isKindOfClass:[NSString class]] ? cmd[@"account"] : nil;
    Class folderClass = NCClass(@"ICFolder");

    id folder = nil;
    BOOL parentStamped = NO;
    @try {
        id parent = nil;
        id account = nil;
        if (parentRef.length) {
            parent = resolvePhysicalDestinationFolder(
                parentRef, accountRef, context
            );
            if (!parent) {
                failWithCode(@"invalid_request", @"Parent folder not found");
            }
            account = folderAccount(parent);
        } else {
            account = resolveAccount(accountRef, context);
            if (!account) {
                failWithCode(@"invalid_request", @"Account not found");
            }
        }
        if ([activeFoldersWithExactTitleInAccount(title, account, objectIdentifier(parent), context) count]) {
            failWithCode(@"conflict", @"A folder with this name already exists in the destination");
        }
        folder = parent
            ? NCCall1(folderClass, @selector(newFolderInParentFolder:), parent)
            : NCCall1(folderClass, @selector(newFolderInAccount:), account);
        if (!folder) {
            failWithCode(@"internal_error", @"ICFolder factory returned nil");
        }
        NCInstanceVoid1(folder, @selector(setTitle:), title);
        if (parentRef.length) {
            parentStamped = stampFolderParentReference(folder);
        }
        // Both ICFolder factories leave the cloud change count at zero, so a
        // brand-new folder reports needsToBePushedToCloud == NO and the sync
        // engine never uploads it. Bump it the way every other write path here
        // does, or the folder stays local no matter how the parent is wired up.
        bumpCloudChangeCount(folder, @"notesctl create_folder");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not create folder", exception);
    }
    // A running Notes.app never faulted this folder in, so its persistent-
    // history merge skips it and the sidebar stays unchanged until the next
    // launch-time full sync. Say so instead of reporting a bare success the
    // caller cannot see in the app.
    BOOL notesAppRunning = cloudSyncHostIsRunning();
    NSArray<NSString *> *warnings = notesAppRunning
        ? @[@"Folder saved, but a running Notes.app does not show helper-created folders until it relaunches. Run `notesctl sync-push` (quits and relaunches Notes.app, only with permission) or quit and reopen Notes.app to make it visible."]
        : @[];
    NSMutableDictionary *response = [@{
        @"status": @"created",
        @"identifier": objectIdentifier(folder) ?: @"",
        @"notesAppRunning": @(notesAppRunning),
        @"warnings": warnings,
    } mutableCopy];
    if (parentRef.length) {
        // Tell the caller whether the CloudKit parent timestamp was actually
        // written. "unverified" means this build of NotesShared did not expose
        // -setParentModificationDate:, so nesting may not survive a sync.
        response[@"parentDurability"] = parentStamped ? @"stamped" : @"unverified";
    }
    output(response);
}

static void handleRenameFolder(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    NSString *title = cmd[@"title"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    if (![title isKindOfClass:[NSString class]] || title.length == 0) {
        failWithCode(@"invalid_request", @"title is required");
    }
    Class folderClass = NCClass(@"ICFolder");
    id folder = nil;
    @try {
        folder = NCCall2(folderClass, @selector(folderWithIdentifier:context:), identifier, context);
    } @catch (NSException *exception) {
        failException(@"Could not fetch folder", exception);
    }
    if (!folder) {
        failWithCode(@"invalid_request", @"Folder not found");
    }
    BOOL titleStamped = NO;
    @try {
        if (!NCResponds(folder, @selector(setTitle:))) {
            failWithCode(@"internal_error", @"ICFolder does not support setTitle:");
        }
        NCInstanceVoid1(folder, @selector(setTitle:), title);
        // -setTitle: writes the title and nothing else, so the folder's
        // last-writer-wins timestamp stays nil and a server echo can revert the
        // rename — same failure class as the create_folder parent fix. Restamp
        // it before saving.
        titleStamped = stampFolderTitleModification(folder);
        // -setTitle: also does not mark the folder as needing a CloudKit push,
        // so a helper rename of an already-synced folder could sit local
        // forever. Bump the change count the way create_folder does, or the new
        // title may never upload.
        bumpCloudChangeCount(folder, @"notesctl rename_folder");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not rename folder", exception);
    }
    // Same visibility class as create_folder: a running Notes.app only merges
    // helper writes for objects it already registered, so the new title may
    // not appear until it relaunches. Report it rather than a bare success.
    BOOL notesAppRunning = cloudSyncHostIsRunning();
    NSArray<NSString *> *warnings = notesAppRunning
        ? @[@"Folder renamed, but a running Notes.app may not show helper-written folder changes until it relaunches. Run `notesctl sync-push` (quits and relaunches Notes.app, only with permission) or quit and reopen Notes.app to make it visible."]
        : @[];
    // Tell the caller whether the CloudKit title timestamp was actually
    // written. "unverified" means this build of NotesShared did not expose
    // -setDateForLastTitleModification:, so the rename may not survive a sync.
    output(@{
        @"status": @"updated",
        @"titleDurability": titleStamped ? @"stamped" : @"unverified",
        @"notesAppRunning": @(notesAppRunning),
        @"warnings": warnings,
    });
}

static BOOL placeAttachmentGlyph(id note, id attachment);

// Normalize a JSON `rows` value into a rectangular NSString grid. Returns nil
// (with *errorOut set) when the shape is invalid. Numbers are stringified the
// way the Python planner does; null becomes the empty string.
// Rows of text cells, padded to one width. Cells from Markdown are attributed strings.
static NSArray<NSArray<NSString *> *> *normalizedTableRows(id rowsValue, NSString **errorOut) {
    if (![rowsValue isKindOfClass:[NSArray class]] || [(NSArray *)rowsValue count] == 0) {
        if (errorOut) {
            *errorOut = @"rows must be a non-empty array of arrays";
        }
        return nil;
    }
    NSUInteger rowCount = [(NSArray *)rowsValue count];
    if (rowCount > kMaxTableDimension) {
        if (errorOut) {
            *errorOut = [NSString stringWithFormat:@"table exceeds the %lu-row/column safety limit",
                         (unsigned long)kMaxTableDimension];
        }
        return nil;
    }
    NSUInteger columnCount = 0;
    for (id row in (NSArray *)rowsValue) {
        if (![row isKindOfClass:[NSArray class]]) {
            if (errorOut) {
                *errorOut = @"rows must be a non-empty array of arrays";
            }
            return nil;
        }
        columnCount = MAX(columnCount, [(NSArray *)row count]);
    }
    if (columnCount == 0) {
        if (errorOut) {
            *errorOut = @"table must contain at least one column";
        }
        return nil;
    }
    if (columnCount > kMaxTableDimension || rowCount > kMaxTableCells / columnCount) {
        if (errorOut) {
            *errorOut = [NSString stringWithFormat:@"table exceeds the %lu-row/column or %lu-cell safety limit",
                         (unsigned long)kMaxTableDimension, (unsigned long)kMaxTableCells];
        }
        return nil;
    }
    NSMutableArray<NSArray<NSString *> *> *normalized = [NSMutableArray array];
    for (NSArray *row in (NSArray *)rowsValue) {
        NSMutableArray<NSString *> *cells = [NSMutableArray arrayWithCapacity:columnCount];
        for (id cell in row) {
            if ([cell isKindOfClass:[NSString class]] || [cell isKindOfClass:[NSAttributedString class]]) {
                [cells addObject:cell];
            } else if ([cell isKindOfClass:[NSNumber class]]) {
                [cells addObject:[(NSNumber *)cell stringValue]];
            } else {
                [cells addObject:@""];
            }
        }
        while (cells.count < columnCount) {
            [cells addObject:@""];
        }
        [normalized addObject:cells];
    }
    return normalized;
}

// Populate an existing table attachment's ICTable with `rows` through the native
// CRDT API (insertRow/ColumnAtIndex: + setAttributedString:columnIndex:rowIndex:),
// then serialize the versioned document into ICAttachment.mergeableData via the
// table model. Returns YES on success; on failure records a warning and leaves
// the (empty) table in place.
// Register ICTable with the CRDT coder; without this the headless serialization
// writes generic CRDT objects but no com.apple.notes.ICTable type entry, so
// Notes (and our decoder) cannot find the table root object and the table
// renders empty. Notes.app performs this registration during its own startup.
static void registerTableWithCRCoder(void) {
    @try {
        Class tableClass = NCClass(@"ICTable");
        if (tableClass && [tableClass respondsToSelector:@selector(registerWithICCRCoder)]) {
            ((void (*)(id, SEL))objc_msgSend)(tableClass, @selector(registerWithICCRCoder));
        }
    } @catch (__unused NSException *exception) {
    }
}

static BOOL populateTableAttachment(id attachment, NSArray<NSArray<NSString *> *> *rows, NSMutableArray<NSString *> *warnings) {
    id model = NCInstance0(attachment, @selector(tableModel));
    id table = NCInstance0(model, @selector(table));
    if (!table) {
        [warnings addObject:@"table cells not written (ICAttachmentTableModel.table unavailable)"];
        return NO;
    }
    NSUInteger wantRows = rows.count;
    NSUInteger wantCols = rows.firstObject.count;
    @try {
        // Resize the freshly-created default grid to the requested shape.
        NSUInteger curRows = NCInstanceUInteger0(table, @selector(rowCount));
        while (curRows < wantRows) {
            ((id (*)(id, SEL, NSUInteger))objc_msgSend)(table, @selector(insertRowAtIndex:), curRows);
            curRows++;
        }
        while (curRows > wantRows) {
            ((void (*)(id, SEL, NSUInteger))objc_msgSend)(table, @selector(removeRowAtIndex:), curRows - 1);
            curRows--;
        }
        NSUInteger curCols = NCInstanceUInteger0(table, @selector(columnCount));
        while (curCols < wantCols) {
            ((id (*)(id, SEL, NSUInteger))objc_msgSend)(table, @selector(insertColumnAtIndex:), curCols);
            curCols++;
        }
        while (curCols > wantCols) {
            ((void (*)(id, SEL, NSUInteger))objc_msgSend)(table, @selector(removeColumnAtIndex:), curCols - 1);
            curCols--;
        }
        // Write every cell (including empty ones) so no seed/default content leaks.
        for (NSUInteger r = 0; r < wantRows; r++) {
            for (NSUInteger c = 0; c < wantCols; c++) {
                id cell = rows[r][c];  // Markdown cells arrive formatted
                NSAttributedString *content = [cell isKindOfClass:[NSAttributedString class]]
                    ? cell : [[NSAttributedString alloc] initWithString:cell];
                ((void (*)(id, SEL, id, NSUInteger, NSUInteger))objc_msgSend)(
                    table, @selector(setAttributedString:columnIndex:rowIndex:), content, c, r);
            }
        }
        // Serialize the CRDT document into the attachment (ZMERGEABLEDATA1) and
        // refresh the note-facing text content so search/snippets see the cells.
        if (NCResponds(model, @selector(writeMergeableData))) {
            NCInstanceVoid0(model, @selector(writeMergeableData));
        }
        if (NCResponds(model, @selector(regenerateTextContentInNote))) {
            NCInstanceVoid0(model, @selector(regenerateTextContentInNote));
        }
        if (NCResponds(attachment, @selector(saveMergeableDataIfNeeded))) {
            NCInstanceVoid0(attachment, @selector(saveMergeableDataIfNeeded));
        }
        return YES;
    } @catch (NSException *exception) {
        [warnings addObject:[NSString stringWithFormat:@"table cells not written (%@)", exception.reason ?: exception.name]];
        return NO;
    }
}

static void handleAddTable(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    NSArray<NSArray<NSString *> *> *rows = nil;
    if (cmd[@"rows"] != nil && cmd[@"rows"] != [NSNull null]) {
        NSString *rowsError = nil;
        rows = normalizedTableRows(cmd[@"rows"], &rowsError);
        if (!rows) {
            failWithCode(@"invalid_request", rowsError ?: @"rows must be a non-empty array of arrays");
        }
    }
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    NSMutableArray<NSString *> *warnings = [NSMutableArray array];
    id attachment = nil;
    BOOL populated = NO;
    @try {
        if (!NCResponds(note, @selector(addTableAttachment))) {
            failWithCode(@"internal_error", @"ICNote does not support addTableAttachment");
        }
        registerTableWithCRCoder();
        NCInstanceVoid0(note, @selector(beginEditing));
        attachment = NCInstance0(note, @selector(addTableAttachment));
        if (!attachment) {
            failWithCode(@"internal_error", @"addTableAttachment returned no attachment");
        }
        if (rows) {
            populated = populateTableAttachment(attachment, rows, warnings);
        }
        // Without its glyph the attachment is saved but never shown.
        if (!placeAttachmentGlyph(note, attachment)) {
            [NSException raise:@"NotesctlAttachmentPlacementFailed"
                        format:@"Could not place the attachment glyph"];
        }
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(attachment, @"notesctl table");
        stampNoteDates(note, NO);
        regenerateAndSaveNote(note, context);
    } @catch (NSException *exception) {
        failException(@"Could not add table attachment", exception);
    }
    NSMutableDictionary *resp = [NSMutableDictionary dictionaryWithDictionary:@{
        @"status": @"updated",
        @"identifier": objectIdentifier(note) ?: identifier,
    }];
    NSString *attachmentID = objectIdentifier(attachment);
    if (attachmentID.length) {
        resp[@"attachmentIdentifier"] = attachmentID;
    }
    if (rows) {
        resp[@"rowCount"] = @(rows.count);
        resp[@"columnCount"] = @(rows.firstObject.count);
        resp[@"cellsWritten"] = @(populated);
    }
    if (warnings.count) {
        resp[@"warnings"] = warnings;
    }
    output(resp);
}

// Extract the hero image as PNG bytes + pixel size from a fetched LPLinkMetadata.
// Image providers coerce to NSImage (not NSData), so load NSImage then re-encode.
// Every preview fetch in one helper call shares this budget, so slow or
// unreachable sites leave bare links instead of outlasting the caller's
// timeout. notesctl/private.py LINK_PREVIEW_BUDGET_SECONDS adds the same
// allowance to the caller's timeout; keep the two equal.
static const NSTimeInterval kLinkPreviewBudgetSeconds = 40.0;
static NSDate *gLinkPreviewDeadline = nil;

// Seconds a preview step may still wait: at most `cap`, and never past the
// shared budget, which starts at the first fetch.
static NSTimeInterval linkPreviewWaitLimit(NSTimeInterval cap) {
    if (!gLinkPreviewDeadline) {
        gLinkPreviewDeadline = [NSDate dateWithTimeIntervalSinceNow:kLinkPreviewBudgetSeconds];
    }
    return MIN(cap, [gLinkPreviewDeadline timeIntervalSinceNow]);
}

static NSData *linkHeroPNG(id meta, CGSize *outSize) {
    if (![meta respondsToSelector:@selector(imageProvider)]) {
        return nil;
    }
    NSTimeInterval heroWait = linkPreviewWaitLimit(8.0);
    if (heroWait <= 0) {
        return nil;
    }
    id ip = ((id (*)(id, SEL))objc_msgSend)(meta, @selector(imageProvider));
    if (!ip || ![ip respondsToSelector:@selector(loadObjectOfClass:completionHandler:)]) {
        return nil;
    }
    __block NSImage *img = nil;
    __block BOOL loaded = NO;
    void (^lh)(id, NSError *) = ^(id o, NSError *e) { (void)e; if ([o isKindOfClass:[NSImage class]]) img = o; loaded = YES; };
    ((void (*)(id, SEL, Class, id))objc_msgSend)(ip, @selector(loadObjectOfClass:completionHandler:), [NSImage class], lh);
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:heroWait];
    while (!loaded && [deadline timeIntervalSinceNow] > 0) {
        [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
    }
    if (!img) {
        return nil;
    }
    NSBitmapImageRep *rep = nil;
    for (NSImageRep *r in img.representations) {
        if ([r isKindOfClass:[NSBitmapImageRep class]]) { rep = (NSBitmapImageRep *)r; break; }
    }
    if (!rep) {
        rep = [NSBitmapImageRep imageRepWithData:img.TIFFRepresentation];
    }
    if (!rep) {
        return nil;
    }
    if (outSize) {
        *outSize = CGSizeMake(rep.pixelsWide, rep.pixelsHigh);
    }
    return [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
}

static NSString *privateTestSaveBarrier(NSString *environmentKey, NSString *label);

// Fetch a LinkPresentation preview (title + summary + thumbnail) and write it onto
// the URL attachment so Notes shows a real card instead of a spinner. Best-effort:
// on no network / fetch failure it returns without touching the attachment, leaving
// a functional bare link. Requires -framework LinkPresentation.
static BOOL populateLinkPreview(id attachment, NSURL *url) {
    if (!attachment || !url) {
        return NO;
    }
    // Copy-store tests pause here to prove no unsaved note body is held
    // across the (possibly slow) fetch.
    if (privateTestSaveBarrier(@"NOTESCTL_PRIVATE_TEST_LINK_PREVIEW_FETCH_BARRIER",
                               @"Link preview fetch").length) {
        return NO;
    }
    Class providerClass = NSClassFromString(@"LPMetadataProvider");
    if (!providerClass) {
        return NO;
    }
    NSTimeInterval metadataWait = linkPreviewWaitLimit(15.0);
    if (metadataWait <= 0) {
        return NO;
    }
    @try {
        __block id meta = nil;
        __block BOOL done = NO;
        id prov = ((id (*)(id, SEL))objc_msgSend)([providerClass alloc], @selector(init));
        if ([prov respondsToSelector:@selector(setTimeout:)]) {
            ((void (*)(id, SEL, NSTimeInterval))objc_msgSend)(prov, @selector(setTimeout:), MIN(12.0, metadataWait));
        }
        void (^handler)(id, NSError *) = ^(id m, NSError *e) { (void)e; meta = m; done = YES; };
        ((void (*)(id, SEL, id, id))objc_msgSend)(prov, @selector(startFetchingMetadataForURL:completionHandler:), url, handler);
        NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:metadataWait];
        while (!done && [deadline timeIntervalSinceNow] > 0) {
            [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
        }
        if (!meta) {
            return NO;
        }
        // Force-load image + icon bytes so the archived metadata renders offline on
        // every synced device (otherwise the item providers archive as lazy stubs).
        SEL providerSels[2] = { @selector(imageProvider), @selector(iconProvider) };
        for (int i = 0; i < 2; i++) {
            if (![meta respondsToSelector:providerSels[i]]) {
                continue;
            }
            id itemProvider = ((id (*)(id, SEL))objc_msgSend)(meta, providerSels[i]);
            if (!itemProvider || ![itemProvider respondsToSelector:@selector(loadObjectOfClass:completionHandler:)]) {
                continue;
            }
            NSTimeInterval providerWait = linkPreviewWaitLimit(8.0);
            if (providerWait <= 0) {
                break;
            }
            __block BOOL loaded = NO;
            void (^lh)(id, NSError *) = ^(id o, NSError *e) { (void)o; (void)e; loaded = YES; };
            ((void (*)(id, SEL, Class, id))objc_msgSend)(itemProvider, @selector(loadObjectOfClass:completionHandler:), [NSData class], lh);
            NSDate *d2 = [NSDate dateWithTimeIntervalSinceNow:providerWait];
            while (!loaded && [d2 timeIntervalSinceNow] > 0) {
                [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
            }
        }
        NSError *archErr = nil;
        NSData *archived = [NSKeyedArchiver archivedDataWithRootObject:meta requiringSecureCoding:YES error:&archErr];
        if (!archived.length) {
            return NO;
        }
        id title = [meta respondsToSelector:@selector(title)] ? ((id (*)(id, SEL))objc_msgSend)(meta, @selector(title)) : nil;
        id summary = [meta respondsToSelector:@selector(summary)] ? ((id (*)(id, SEL))objc_msgSend)(meta, @selector(summary)) : nil;
        if ([title isKindOfClass:[NSString class]] && [title length] && NCResponds(attachment, @selector(setTitle:))) {
            NCInstanceVoid1(attachment, @selector(setTitle:), title);
        }
        if ([summary isKindOfClass:[NSString class]] && [summary length] && NCResponds(attachment, @selector(setSummary:))) {
            NCInstanceVoid1(attachment, @selector(setSummary:), summary);
        }
        if (NCResponds(attachment, @selector(setLinkPresentationArchivedMetadata:))) {
            NCInstanceVoid1(attachment, @selector(setLinkPresentationArchivedMetadata:), archived);
        }
        // iOS renders the big link-card thumbnail from a synced preview image (an
        // ICAttachmentPreviewImage child + its on-disk PNG), NOT from the embedded
        // LPImage in the archived metadata (that path is macOS-only). Without it the
        // card syncs as an endless spinner on iPhone. The PNG travels inside the URL
        // attachment's own CloudKit record (+[ICAttachment addPreviewImages:toRecord:]
        // adds it as a PreviewImages asset), so the attachment bump below uploads it.
        SEL previewSel = @selector(updateAttachmentPreviewImageWithImageData:size:scale:appearanceType:scaleWhenDrawing:metadata:sendNotification:);
        if (NCResponds(attachment, previewSel)) {
            CGSize heroSize = CGSizeZero;
            NSData *heroPNG = linkHeroPNG(meta, &heroSize);
            if (heroPNG.length && heroSize.width >= 1 && heroSize.height >= 1) {
                @try {
                    ((id (*)(id, SEL, id, CGSize, double, unsigned long long, BOOL, id, BOOL))objc_msgSend)(
                        attachment, previewSel, heroPNG, heroSize, 1.0, 0ULL, YES, nil, NO);
                } @catch (__unused NSException *exception) {
                    // No hero preview: iOS still gets title + favicon from the metadata blob.
                }
            }
        }
        // The URL attachment itself must be marked dirty so its record, which carries
        // the metadata and the preview PNG, uploads (the note syncing is not enough).
        bumpCloudChangeCount(attachment, @"notesctl link");
        if ([attachment respondsToSelector:@selector(setValue:forKey:)]) {
            @try {
                NSDate *now = [NSDate date];
                [attachment setValue:now forKey:@"previewUpdateDate"];
                [attachment setValue:now forKey:@"modificationDate"];
            } @catch (__unused NSException *exception) {
            }
        }
        return YES;
    } @catch (__unused NSException *exception) {
        return NO;
    }
}

// When NOTESCTL_PRIVATE_STORE points at a validated copy, redirect every
// ICAccount on-disk path into that copy's Accounts/ tree. Attachment factories
// can create media before Core Data saves, so this must be installed centrally
// before any mutation handler runs, not lazily in individual handlers.
static NSString *gCopyStoreDir = nil;
static IMP gOrigAccountFilesDirectoryURL = NULL;
static IMP gOrigSystemPaperDirectoryURL = NULL;
static IMP gOrigSystemPaperBundlesDirectoryURL = NULL;
static IMP gOrigFallbackImageDirectoryURL = NULL;
static BOOL gCopyStoreRedirectsInstalled = NO;

// Failure injection for the copy-store tests. A hook fires only against a
// validated copy of the Notes database: on the live library an inherited
// NOTESCTL_PRIVATE_TEST_* variable must never turn a committed write into a
// reported failure.
static BOOL privateTestFailureEnabled(NSString *name) {
    if (!gCopyStoreDir.length) {
        return NO;
    }
    NSString *value = [[[NSProcessInfo processInfo] environment] objectForKey:name];
    return [value isKindOfClass:[NSString class]] && [value isEqualToString:@"1"];
}

static BOOL isLiteralPathComponent(NSString *value) {
    if (![value isKindOfClass:[NSString class]] || value.length == 0 ||
        [value isEqualToString:@"."] || [value isEqualToString:@".."] ||
        [value rangeOfString:@"/"].location != NSNotFound ||
        [value rangeOfString:@"\\"].location != NSNotFound ||
        [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding] > 255 ||
        ![[value lastPathComponent] isEqualToString:value]) {
        return NO;
    }
    for (NSUInteger index = 0; index < value.length; index++) {
        if ([value characterAtIndex:index] == 0) {
            return NO;
        }
    }
    return YES;
}

static BOOL canonicalPathIsContainedByRoot(NSString *path, NSString *root) {
    NSString *canonicalPath = canonicalStorePath(path);
    NSString *canonicalRoot = canonicalStorePath(root);
    if ([canonicalPath isEqualToString:canonicalRoot]) {
        return YES;
    }
    NSString *prefix = [canonicalRoot isEqualToString:@"/"]
        ? canonicalRoot
        : [canonicalRoot stringByAppendingString:@"/"];
    return [canonicalPath hasPrefix:prefix];
}

static NSURL *copyStoreAccountURL(id account, NSString *suffix) {
    if (!gCopyStoreDir.length || !account) {
        return nil;
    }
    NSString *acctId = nil;
    @try {
        acctId = [account valueForKey:@"identifier"];
    } @catch (__unused NSException *exception) {
    }
    if (![acctId isKindOfClass:[NSString class]] || acctId.length == 0) {
        failWithCode(@"invalid_request", @"copy-store account is missing an identifier");
    }
    if (!isLiteralPathComponent(acctId)) {
        failWithCode(@"invalid_request", @"copy-store account identifier is not a safe path component");
    }

    NSString *copyRoot = canonicalStorePath(gCopyStoreDir);
    NSString *accountsRoot = canonicalStorePath([copyRoot stringByAppendingPathComponent:@"Accounts"]);
    if (!canonicalPathIsContainedByRoot(accountsRoot, copyRoot)) {
        failWithCode(@"invalid_request", @"copy-store Accounts directory escapes the copy root");
    }
    NSString *accountRoot = canonicalStorePath([accountsRoot stringByAppendingPathComponent:acctId]);
    if (!canonicalPathIsContainedByRoot(accountRoot, accountsRoot)) {
        failWithCode(@"invalid_request", @"copy-store account directory escapes the Accounts root");
    }

    NSString *relativeSuffix = suffix ?: @"";
    while ([relativeSuffix hasPrefix:@"/"]) {
        relativeSuffix = [relativeSuffix substringFromIndex:1];
    }
    NSString *path = relativeSuffix.length
        ? canonicalStorePath([accountRoot stringByAppendingPathComponent:relativeSuffix])
        : accountRoot;
    if (!canonicalPathIsContainedByRoot(path, accountRoot)) {
        failWithCode(@"invalid_request", @"copy-store attachment directory escapes the account root");
    }

    NSError *createError = nil;
    if (![[NSFileManager defaultManager] createDirectoryAtPath:path
                                    withIntermediateDirectories:YES
                                                     attributes:nil
                                                          error:&createError]) {
        failWithCode(@"internal_error", createError.localizedDescription ?: @"Could not create copy-store attachment directory");
    }
    NSString *createdPath = canonicalStorePath(path);
    if (!canonicalPathIsContainedByRoot(createdPath, accountRoot)) {
        failWithCode(@"invalid_request", @"copy-store attachment directory resolved outside the account root");
    }
    return [NSURL fileURLWithPath:createdPath isDirectory:YES];
}

static NSURL *swizzledAccountFilesDirectoryURL(id self, SEL _cmd) {
    NSURL *copyURL = copyStoreAccountURL(self, @"");
    if (copyURL) {
        return copyURL;
    }
    return ((NSURL * (*)(id, SEL))gOrigAccountFilesDirectoryURL)(self, _cmd);
}

static NSURL *swizzledSystemPaperDirectoryURL(id self, SEL _cmd) {
    NSURL *copyURL = copyStoreAccountURL(self, @"/Paper");
    if (copyURL) {
        return copyURL;
    }
    return ((NSURL * (*)(id, SEL))gOrigSystemPaperDirectoryURL)(self, _cmd);
}

static NSURL *swizzledSystemPaperBundlesDirectoryURL(id self, SEL _cmd) {
    NSURL *copyURL = copyStoreAccountURL(self, @"/Paper/Bundles");
    if (copyURL) {
        return copyURL;
    }
    return ((NSURL * (*)(id, SEL))gOrigSystemPaperBundlesDirectoryURL)(self, _cmd);
}

static NSURL *swizzledFallbackImageDirectoryURL(id self, SEL _cmd) {
    NSURL *copyURL = copyStoreAccountURL(self, @"/FallbackImages");
    if (copyURL) {
        return copyURL;
    }
    return ((NSURL * (*)(id, SEL))gOrigFallbackImageDirectoryURL)(self, _cmd);
}

static void installCopyStoreRedirectsIfNeeded(void) {
    if (gCopyStoreRedirectsInstalled) {
        return;
    }
    gCopyStoreDir = [gValidatedPrivateStorePath stringByDeletingLastPathComponent];
    if (!gCopyStoreDir.length) {
        return;
    }
    Class accountClass = NCClass(@"ICAccount");
    if (!accountClass) {
        failWithCode(@"copy_store_redirection_unavailable", @"ICAccount is unavailable for copy-store path isolation");
    }
    Method accountFiles = class_getInstanceMethod(accountClass, @selector(accountFilesDirectoryURL));
    Method paper = class_getInstanceMethod(accountClass, @selector(systemPaperDirectoryURL));
    Method paperBundles = class_getInstanceMethod(accountClass, @selector(systemPaperBundlesDirectoryURL));
    Method fallbackImages = class_getInstanceMethod(accountClass, @selector(fallbackImageDirectoryURL));
    if (!accountFiles || !paper || !paperBundles || !fallbackImages) {
        failWithCode(
            @"copy_store_redirection_unavailable",
            @"This NotesShared build does not expose every copy-store path redirect"
        );
    }

    // Resolve every original IMP before changing the first method. A partial
    // redirect is unsafe because one factory could still write into live Notes.
    IMP accountFilesIMP = method_getImplementation(accountFiles);
    IMP paperIMP = method_getImplementation(paper);
    IMP paperBundlesIMP = method_getImplementation(paperBundles);
    IMP fallbackImagesIMP = method_getImplementation(fallbackImages);
    if (!accountFilesIMP || !paperIMP || !paperBundlesIMP || !fallbackImagesIMP) {
        failWithCode(
            @"copy_store_redirection_unavailable",
            @"Could not snapshot every copy-store path implementation"
        );
    }
    gOrigAccountFilesDirectoryURL = accountFilesIMP;
    gOrigSystemPaperDirectoryURL = paperIMP;
    gOrigSystemPaperBundlesDirectoryURL = paperBundlesIMP;
    gOrigFallbackImageDirectoryURL = fallbackImagesIMP;
    method_setImplementation(accountFiles, (IMP)swizzledAccountFilesDirectoryURL);
    method_setImplementation(paper, (IMP)swizzledSystemPaperDirectoryURL);
    method_setImplementation(paperBundles, (IMP)swizzledSystemPaperBundlesDirectoryURL);
    method_setImplementation(fallbackImages, (IMP)swizzledFallbackImageDirectoryURL);
    gCopyStoreRedirectsInstalled = YES;
}

static NSColor *pkColorFromDict(NSDictionary *color) {
    double red = [color[@"red"] doubleValue] / 255.0;
    double green = [color[@"green"] doubleValue] / 255.0;
    double blue = [color[@"blue"] doubleValue] / 255.0;
    double rawAlpha = color[@"alpha"] ? [color[@"alpha"] doubleValue] : 1.0;
    CGFloat r = isfinite(red) ? fmin(1.0, fmax(0.0, red)) : 0.0;
    CGFloat g = isfinite(green) ? fmin(1.0, fmax(0.0, green)) : 0.0;
    CGFloat b = isfinite(blue) ? fmin(1.0, fmax(0.0, blue)) : 0.0;
    CGFloat alpha = isfinite(rawAlpha) ? fmin(1.0, fmax(0.0, rawAlpha)) : 1.0;
    return [NSColor colorWithSRGBRed:r green:g blue:b alpha:alpha];
}

static PKInkType pkInkTypeFromName(NSString *inkName) {
    if ([inkName isEqualToString:@"com.apple.ink.marker"]) {
        return PKInkTypeMarker;
    }
    if ([inkName isEqualToString:@"com.apple.ink.pencil"]) {
        return PKInkTypePencil;
    }
    if ([inkName isEqualToString:@"com.apple.ink.monoline"]) {
        return PKInkTypeMonoline;
    }
    if ([inkName isEqualToString:@"com.apple.ink.fountainPen"]) {
        return PKInkTypeFountainPen;
    }
    if ([inkName isEqualToString:@"com.apple.ink.watercolor"]) {
        return PKInkTypeWatercolor;
    }
    if ([inkName isEqualToString:@"com.apple.ink.crayon"]) {
        return PKInkTypeCrayon;
    }
    if ([inkName isEqualToString:@"com.apple.ink.reed"]) {
        return PKInkTypeReed;
    }
    return PKInkTypePen;
}

static PKDrawing *pkDrawingFromStrokes(NSArray<NSDictionary *> *strokes) {
    if (![strokes isKindOfClass:[NSArray class]] || strokes.count > kMaxSVGStrokes) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"drawing exceeds the %lu-stroke safety limit",
                                           (unsigned long)kMaxSVGStrokes]);
    }
    NSMutableArray<PKStroke *> *pkStrokes = [NSMutableArray array];
    NSDate *now = [NSDate date];
    NSUInteger totalPoints = 0;
    for (id strokeValue in strokes) {
        if (![strokeValue isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_request", @"drawing strokes must be objects");
        }
        NSDictionary *stroke = (NSDictionary *)strokeValue;
        NSArray *points = stroke[@"points"];
        if (![points isKindOfClass:[NSArray class]] || points.count < 1) {
            continue;
        }
        if (points.count > kMaxSVGPoints - totalPoints) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"drawing exceeds the %lu-point safety limit",
                                               (unsigned long)kMaxSVGPoints]);
        }
        totalPoints += points.count;
        double width = stroke[@"width"] ? [stroke[@"width"] doubleValue] : 2.0;
        if (!isfinite(width) || width <= 0 || width > kMaxDrawingPointWidth) {
            width = 2.0;
        }
        NSDictionary *colorValue = [stroke[@"color"] isKindOfClass:[NSDictionary class]] ? stroke[@"color"] : @{};
        NSColor *color = pkColorFromDict(colorValue);
        NSString *inkName = stroke[@"inkType"];
        PKInk *ink = [[PKInk alloc] initWithInkType:pkInkTypeFromName(inkName) color:color];
        double strokeOpacity = stroke[@"opacity"] ? [stroke[@"opacity"] doubleValue] : color.alphaComponent;
        if (!isfinite(strokeOpacity)) {
            strokeOpacity = color.alphaComponent;
        }
        strokeOpacity = fmin(1.0, fmax(0.0, strokeOpacity));
        NSMutableArray<PKStrokePoint *> *controlPoints = [NSMutableArray array];
        NSUInteger count = points.count;
        for (NSUInteger i = 0; i < count; i++) {
            if (![points[i] isKindOfClass:[NSDictionary class]]) {
                failWithCode(@"invalid_request", @"drawing points must be objects");
            }
            NSDictionary *pt = points[i];
            double x = [pt[@"x"] doubleValue];
            double y = [pt[@"y"] doubleValue];
            if (!isfinite(x) || !isfinite(y) || fabs(x) > kMaxDrawingCoordinateMagnitude ||
                fabs(y) > kMaxDrawingCoordinateMagnitude) {
                failWithCode(@"invalid_request", @"drawing coordinates are outside the supported range");
            }
            CGPoint loc = CGPointMake(x, y);
            double t = (count > 1) ? ((double)i / (double)(count - 1)) : 0.0;
            double pointWidth = pt[@"width"] ? [pt[@"width"] doubleValue] : width;
            double pointOpacity = pt[@"opacity"] ? [pt[@"opacity"] doubleValue] : strokeOpacity;
            if (!isfinite(pointWidth) || pointWidth <= 0 || pointWidth > kMaxDrawingPointWidth) {
                pointWidth = width;
            }
            if (!isfinite(pointOpacity)) {
                pointOpacity = strokeOpacity;
            }
            pointOpacity = fmin(1.0, fmax(0.0, pointOpacity));
            PKStrokePoint *sp = [[PKStrokePoint alloc] initWithLocation:loc
                                                             timeOffset:t
                                                                   size:CGSizeMake(pointWidth, pointWidth)
                                                                opacity:pointOpacity
                                                                  force:1.0
                                                                azimuth:0.0
                                                               altitude:M_PI_2];
            [controlPoints addObject:sp];
        }
        if (controlPoints.count == 1) {
            [controlPoints addObject:controlPoints[0]];
        }
        PKStrokePath *path = [[PKStrokePath alloc] initWithControlPoints:controlPoints creationDate:now];
        PKStroke *pkStroke = [[PKStroke alloc] initWithInk:ink strokePath:path
                                                  transform:CGAffineTransformIdentity mask:nil];
        [pkStrokes addObject:pkStroke];
    }
    if (!pkStrokes.count) {
        return nil;
    }
    return [[PKDrawing alloc] initWithStrokes:pkStrokes];
}

static BOOL capabilityHostActive(void) {
    return [[[[NSProcessInfo processInfo] environment] objectForKey:@"NOTESCTL_CAPABILITY_HOST_ACTIVE"] isEqualToString:@"1"];
}

static BOOL capabilityHostEnvironmentPresent(void) {
    NSDictionary<NSString *, NSString *> *environment = [[NSProcessInfo processInfo] environment];
    return environment[@"NOTESCTL_CAPABILITY_HOST_ACTIVE"] != nil ||
        environment[@"NOTESCTL_CAPABILITY_RUNTIME"] != nil ||
        environment[@"NOTESCTL_CAPABILITY_HOST_CDHASH"] != nil;
}

static BOOL validCapabilityHostCDHash(NSString *value) {
    if (![value isKindOfClass:[NSString class]] || value.length != 40) return NO;
    const char *characters = value.UTF8String;
    if (!characters || strlen(characters) != 40) return NO;
    for (NSUInteger index = 0; index < 40; index++) {
        char character = characters[index];
        if (!((character >= '0' && character <= '9') ||
              (character >= 'a' && character <= 'f'))) return NO;
    }
    return YES;
}

static NSString *capabilityHostCDHash(SecStaticCodeRef code) {
    if (!code) return nil;
    CFDictionaryRef information = NULL;
    OSStatus status = SecCodeCopySigningInformation(
        code,
        kSecCSSigningInformation,
        &information);
    if (status != errSecSuccess || !information) return nil;
    NSDictionary *signing = CFBridgingRelease(information);
    NSData *unique = signing[(__bridge id)kSecCodeInfoUnique];
    if (![unique isKindOfClass:[NSData class]] || unique.length != 20) return nil;
    const unsigned char *bytes = unique.bytes;
    NSMutableString *encoded = [NSMutableString stringWithCapacity:40];
    for (NSUInteger index = 0; index < unique.length; index++) {
        [encoded appendFormat:@"%02x", bytes[index]];
    }
    return encoded;
}

static BOOL sameSealedFileIdentity(struct stat left, struct stat right) {
    return left.st_dev == right.st_dev &&
        left.st_ino == right.st_ino &&
        left.st_mode == right.st_mode &&
        left.st_uid == right.st_uid &&
        left.st_nlink == right.st_nlink &&
        left.st_size == right.st_size &&
        left.st_mtimespec.tv_sec == right.st_mtimespec.tv_sec &&
        left.st_mtimespec.tv_nsec == right.st_mtimespec.tv_nsec &&
        left.st_ctimespec.tv_sec == right.st_ctimespec.tv_sec &&
        left.st_ctimespec.tv_nsec == right.st_ctimespec.tv_nsec;
}

static NSString *validatedCapabilityRuntime(NSString **appPathOut) {
    NSDictionary<NSString *, NSString *> *environment = [[NSProcessInfo processInfo] environment];
    NSString *active = environment[@"NOTESCTL_CAPABILITY_HOST_ACTIVE"];
    NSString *runtime = environment[@"NOTESCTL_CAPABILITY_RUNTIME"];
    NSString *expectedCDHash = environment[@"NOTESCTL_CAPABILITY_HOST_CDHASH"];
    NSString *configuredApp = environment[@"NOTESCTL_CAPABILITY_HOST_APP"];
    if (![active isEqualToString:@"1"] ||
        ![runtime isKindOfClass:[NSString class]] || !runtime.length || !runtime.isAbsolutePath ||
        ![configuredApp isKindOfClass:[NSString class]] || !configuredApp.length || !configuredApp.isAbsolutePath ||
        !validCapabilityHostCDHash(expectedCDHash)) return nil;

    NSString *standard = runtime.stringByStandardizingPath;
    NSString *resolved = runtime.stringByResolvingSymlinksInPath;
    if (![runtime isEqualToString:standard] || ![runtime isEqualToString:resolved] ||
        ![runtime.lastPathComponent isEqualToString:@"CapabilityRuntime"]) return nil;
    NSString *resources = runtime.stringByDeletingLastPathComponent;
    NSString *contents = resources.stringByDeletingLastPathComponent;
    NSString *app = contents.stringByDeletingLastPathComponent;
    if (![resources.lastPathComponent isEqualToString:@"Resources"] ||
        ![contents.lastPathComponent isEqualToString:@"Contents"] ||
        ![app.pathExtension isEqualToString:@"app"] ||
        ![configuredApp isEqualToString:app] ||
        ![configuredApp.stringByStandardizingPath isEqualToString:configuredApp] ||
        ![app.stringByResolvingSymlinksInPath isEqualToString:app]) return nil;

    struct stat runtimeMetadata;
    struct stat appMetadata;
    if (lstat(runtime.fileSystemRepresentation, &runtimeMetadata) != 0 ||
        !S_ISDIR(runtimeMetadata.st_mode) || S_ISLNK(runtimeMetadata.st_mode) ||
        lstat(app.fileSystemRepresentation, &appMetadata) != 0 ||
        !S_ISDIR(appMetadata.st_mode) || S_ISLNK(appMetadata.st_mode)) return nil;
    if (appPathOut) *appPathOut = app;
    return runtime;
}

static NSString *validatedSealedCapabilityPath(NSString *environmentKey, NSString *directoryName, NSString *fileName, BOOL executable) {
    NSDictionary<NSString *, NSString *> *environment = [[NSProcessInfo processInfo] environment];
    NSString *runtime = validatedCapabilityRuntime(NULL);
    NSString *path = environment[environmentKey];
    if (!runtime.length || ![path isKindOfClass:[NSString class]] || !path.length) return nil;
    NSString *standard = [[runtime stringByAppendingPathComponent:directoryName]
        stringByAppendingPathComponent:fileName];
    if (![path isEqualToString:standard] ||
        ![standard.stringByResolvingSymlinksInPath isEqualToString:standard]) return nil;
    struct stat metadata;
    if (lstat(standard.fileSystemRepresentation, &metadata) != 0 || !S_ISREG(metadata.st_mode) || S_ISLNK(metadata.st_mode)) return nil;
    if (executable && access(standard.fileSystemRepresentation, X_OK) != 0) return nil;
    return standard;
}

static NSString *verifiedSealedCapabilityPath(NSString *environmentKey, NSString *directoryName, NSString *fileName, BOOL executable) {
    NSString *target = validatedSealedCapabilityPath(environmentKey, directoryName, fileName, executable);
    NSString *app = nil;
    NSString *runtime = validatedCapabilityRuntime(&app);
    NSString *expectedCDHash = [[[NSProcessInfo processInfo] environment]
        objectForKey:@"NOTESCTL_CAPABILITY_HOST_CDHASH"];
    if (!target.length || !runtime.length || !app.length || !validCapabilityHostCDHash(expectedCDHash)) return nil;

    struct stat before;
    if (lstat(target.fileSystemRepresentation, &before) != 0 ||
        !S_ISREG(before.st_mode) || S_ISLNK(before.st_mode) ||
        (executable && access(target.fileSystemRepresentation, X_OK) != 0)) return nil;

    SecStaticCodeRef staticCode = NULL;
    OSStatus createStatus = SecStaticCodeCreateWithPath(
        (__bridge CFURLRef)[NSURL fileURLWithPath:app isDirectory:YES],
        kSecCSDefaultFlags,
        &staticCode);
    SecCSFlags validationFlags =
        kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode;
    BOOL trusted = createStatus == errSecSuccess && staticCode &&
        SecStaticCodeCheckValidity(staticCode, validationFlags, NULL) == errSecSuccess &&
        [[capabilityHostCDHash(staticCode) lowercaseString] isEqualToString:expectedCDHash];
    if (staticCode) CFRelease(staticCode);
    if (!trusted) return nil;

    struct stat after;
    if (lstat(target.fileSystemRepresentation, &after) != 0 ||
        !S_ISREG(after.st_mode) || S_ISLNK(after.st_mode) ||
        !sameSealedFileIdentity(before, after) ||
        (executable && access(target.fileSystemRepresentation, X_OK) != 0)) return nil;
    return target;
}

static NSString *paperKitCreateBinaryPath(void) {
    NSDictionary<NSString *, NSString *> *env = [[NSProcessInfo processInfo] environment];
    NSString *override = env[@"NOTESCTL_PAPERKIT_CREATE_PATH"];
    if (capabilityHostEnvironmentPresent()) {
        if (!capabilityHostActive()) return nil;
        return validatedSealedCapabilityPath(@"NOTESCTL_PAPERKIT_CREATE_PATH", @"bin", @"notesctl-paperkit-create", YES);
    }
    if ([override isKindOfClass:[NSString class]] && override.length > 0) {
        return [override stringByExpandingTildeInPath];
    }
    NSString *exe = [NSProcessInfo processInfo].arguments.firstObject;
    NSString *dir = exe.length ? [exe stringByDeletingLastPathComponent] : @"";
    NSArray<NSString *> *candidates = @[
        [dir stringByAppendingPathComponent:@"notesctl-paperkit-create"],
        [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/NotesCTL/Client/notesctl-paperkit-create"],
    ];
    for (NSString *candidate in candidates) {
        if ([[NSFileManager defaultManager] isExecutableFileAtPath:candidate]) {
            return candidate;
        }
    }
    return nil;
}

typedef NS_ENUM(NSUInteger, NCPaperKitCreateFailure) {
    NCPaperKitCreateFailureNone = 0,
    NCPaperKitCreateFailureHelperUnavailable,
    NCPaperKitCreateFailureHelperFailed,
    NCPaperKitCreateFailureTimeout,
    NCPaperKitCreateFailureOutputTooLarge,
    NCPaperKitCreateFailureMalformedOutput,
    NCPaperKitCreateFailureInvalidDrawing,
    NCPaperKitCreateFailureRenderFailed,
};

static void paperKitReadPipe(NSFileHandle *handle,
                             NSUInteger byteLimit,
                             NSMutableData *output,
                             BOOL *overflowOut,
                             pid_t childPID) {
    @autoreleasepool {
        BOOL terminatedForOverflow = NO;
        while (true) {
            NSData *chunk = [handle readDataOfLength:65536];
            if (!chunk.length) {
                break;
            }
            NSUInteger remaining = output.length < byteLimit ? byteLimit - output.length : 0;
            if (remaining) {
                NSUInteger accepted = MIN(remaining, chunk.length);
                [output appendBytes:chunk.bytes length:accepted];
            }
            if (chunk.length > remaining) {
                if (overflowOut) {
                    *overflowOut = YES;
                }
                if (!terminatedForOverflow && childPID > 0) {
                    terminatedForOverflow = YES;
                    kill(childPID, SIGTERM);
                }
            }
        }
    }
}

static NSDictionary *callPaperKitCreate(NSDictionary *drawingSpec,
                                        NCPaperKitCreateFailure *failureOut) {
    if (failureOut) {
        *failureOut = NCPaperKitCreateFailureNone;
    }
    NSString *binary = paperKitCreateBinaryPath();
    if (!binary.length) {
        NCPaperKitCreateFailure failure = capabilityHostEnvironmentPresent()
            ? NCPaperKitCreateFailureHelperFailed
            : NCPaperKitCreateFailureHelperUnavailable;
        if (failureOut) *failureOut = failure;
        return nil;
    }
    NSDictionary *payload = @{ @"drawing": drawingSpec ?: @{} };
    NSData *input = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
    if (!input.length) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureInvalidDrawing;
        return nil;
    }
    NSPipe *inPipe = [NSPipe pipe];
    NSPipe *outPipe = [NSPipe pipe];
    NSPipe *errPipe = [NSPipe pipe];
    NSTask *task = [[NSTask alloc] init];
    task.standardInput = inPipe;
    task.standardOutput = outPipe;
    task.standardError = errPipe;
    dispatch_semaphore_t terminated = dispatch_semaphore_create(0);
    task.terminationHandler = ^(__unused NSTask *finishedTask) {
        dispatch_semaphore_signal(terminated);
    };

    NSString *verifiedBinary = paperKitCreateBinaryPath();
    if (capabilityHostEnvironmentPresent()) {
        verifiedBinary = verifiedSealedCapabilityPath(
            @"NOTESCTL_PAPERKIT_CREATE_PATH",
            @"bin",
            @"notesctl-paperkit-create",
            YES);
    }
    if (!verifiedBinary.length || ![verifiedBinary isEqualToString:binary]) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureHelperFailed;
        return nil;
    }
    task.launchPath = verifiedBinary;
    @try {
        [task launch];
    } @catch (__unused NSException *exception) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureHelperFailed;
        return nil;
    }

    pid_t childPID = task.processIdentifier;
    NSMutableData *stdoutData = [NSMutableData data];
    NSMutableData *stderrData = [NSMutableData data];
    __block BOOL stdoutOverflow = NO;
    __block BOOL stderrOverflow = NO;
    __block BOOL inputWriteFailed = NO;
    dispatch_group_t ioGroup = dispatch_group_create();
    dispatch_queue_t ioQueue = dispatch_get_global_queue(QOS_CLASS_UTILITY, 0);

    dispatch_group_async(ioGroup, ioQueue, ^{
        paperKitReadPipe(
            [outPipe fileHandleForReading],
            kMaxPaperKitChildStdoutBytes,
            stdoutData,
            &stdoutOverflow,
            childPID);
    });
    dispatch_group_async(ioGroup, ioQueue, ^{
        paperKitReadPipe(
            [errPipe fileHandleForReading],
            kMaxPaperKitChildStderrBytes,
            stderrData,
            &stderrOverflow,
            childPID);
    });
    dispatch_group_async(ioGroup, ioQueue, ^{
        NSFileHandle *writer = [inPipe fileHandleForWriting];
        // A child that exits without reading its input would otherwise raise
        // SIGPIPE here and kill this process before it can report anything;
        // with the flag set the write fails and the @catch below records it.
        (void)fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1);
        @try {
            [writer writeData:input];
        } @catch (__unused NSException *exception) {
            inputWriteFailed = YES;
        }
        @try {
            [writer closeFile];
        } @catch (__unused NSException *exception) {
        }
    });

    dispatch_time_t deadline = dispatch_time(
        DISPATCH_TIME_NOW,
        (int64_t)(kPaperKitChildTimeoutSeconds * (double)NSEC_PER_SEC));
    BOOL timedOut = dispatch_semaphore_wait(terminated, deadline) != 0;
    if (timedOut) {
        kill(childPID, SIGTERM);
        dispatch_time_t grace = dispatch_time(DISPATCH_TIME_NOW, 250 * NSEC_PER_MSEC);
        if (dispatch_semaphore_wait(terminated, grace) != 0) {
            kill(childPID, SIGKILL);
            dispatch_semaphore_wait(terminated, DISPATCH_TIME_FOREVER);
        }
    }
    [task waitUntilExit];
    dispatch_group_wait(ioGroup, DISPATCH_TIME_FOREVER);

    if (timedOut) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureTimeout;
        return nil;
    }
    if (stdoutOverflow || stderrOverflow) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureOutputTooLarge;
        return nil;
    }
    if (inputWriteFailed) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureHelperFailed;
        return nil;
    }
    if (task.terminationStatus != 0) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureHelperFailed;
        return nil;
    }
    id json = [NSJSONSerialization JSONObjectWithData:stdoutData options:0 error:nil];
    if (![json isKindOfClass:[NSDictionary class]]) {
        if (failureOut) *failureOut = NCPaperKitCreateFailureMalformedOutput;
        return nil;
    }
    if (![json[@"status"] isEqualToString:@"ok"]) {
        NSString *code = [json[@"code"] isKindOfClass:[NSString class]] ? json[@"code"] : nil;
        NCPaperKitCreateFailure failure = [code isEqualToString:@"invalid_drawing"]
            ? NCPaperKitCreateFailureInvalidDrawing
            : ([code isEqualToString:@"paperkit_render_failed"]
                ? NCPaperKitCreateFailureRenderFailed
                : NCPaperKitCreateFailureHelperFailed);
        if (failureOut) *failureOut = failure;
        return nil;
    }
    return json;
}

static BOOL paperKitJSONNumber(id value) {
    return [value isKindOfClass:[NSNumber class]] && !NCIsJSONBoolean(value);
}

static BOOL paperKitReadCount(id value, NSUInteger maximum, NSUInteger *countOut) {
    if (!paperKitJSONNumber(value)) {
        return NO;
    }
    double raw = [value doubleValue];
    if (!isfinite(raw) || raw < 0 || floor(raw) != raw || raw > (double)maximum) {
        return NO;
    }
    if (countOut) {
        *countOut = (NSUInteger)raw;
    }
    return YES;
}

static NSData *paperKitDecodeBase64(NSString *encoded, NSUInteger byteLimit) {
    if (![encoded isKindOfClass:[NSString class]] || !encoded.length) {
        return nil;
    }
    NSUInteger encodedLimit = ((byteLimit + 2) / 3) * 4;
    if (encoded.length > encodedLimit) {
        return nil;
    }
    NSData *decoded = [[NSData alloc] initWithBase64EncodedString:encoded options:0];
    if (!decoded.length || decoded.length > byteLimit) {
        return nil;
    }
    return decoded;
}

static BOOL paperKitPreviewDimensionsForBounds(CGRect bounds,
                                               NSUInteger *widthOut,
                                               NSUInteger *heightOut) {
    double rawWidth = ceil(CGRectGetWidth(bounds) * 2.0);
    double rawHeight = ceil(CGRectGetHeight(bounds) * 2.0);
    if (!isfinite(rawWidth) || !isfinite(rawHeight) ||
        rawWidth <= 0 || rawHeight <= 0 ||
        rawWidth > (double)kMaxPaperKitPreviewDimension ||
        rawHeight > (double)kMaxPaperKitPreviewDimension) {
        return NO;
    }
    NSUInteger width = MAX((NSUInteger)rawWidth, 64);
    NSUInteger height = MAX((NSUInteger)rawHeight, 64);
    if (height == 0 || width > kMaxPaperKitPreviewPixels / height) {
        return NO;
    }
    if (widthOut) *widthOut = width;
    if (heightOut) *heightOut = height;
    return YES;
}

static BOOL paperKitPNGDimensions(NSData *png, NSUInteger *widthOut, NSUInteger *heightOut) {
    static const unsigned char signature[] = {0x89, 'P', 'N', 'G', 0x0d, 0x0a, 0x1a, 0x0a};
    if (![png isKindOfClass:[NSData class]] || png.length < 24) {
        return NO;
    }
    const unsigned char *bytes = png.bytes;
    if (memcmp(bytes, signature, sizeof(signature)) != 0 || memcmp(bytes + 12, "IHDR", 4) != 0) {
        return NO;
    }
    uint32_t width = ((uint32_t)bytes[16] << 24) |
        ((uint32_t)bytes[17] << 16) |
        ((uint32_t)bytes[18] << 8) |
        (uint32_t)bytes[19];
    uint32_t height = ((uint32_t)bytes[20] << 24) |
        ((uint32_t)bytes[21] << 16) |
        ((uint32_t)bytes[22] << 8) |
        (uint32_t)bytes[23];
    if (!width || !height) {
        return NO;
    }
    if (widthOut) *widthOut = width;
    if (heightOut) *heightOut = height;
    return YES;
}

static BOOL validatedPaperKitCreateResult(NSDictionary *result,
                                          NSDictionary *drawingSpec,
                                          PKDrawing **drawingOut,
                                          NSData **previewOut,
                                          CGRect *boundsOut,
                                          NSString **shapePersistenceOut,
                                          NSArray<NSString *> **warningsOut) {
    if (![result isKindOfClass:[NSDictionary class]] || ![result[@"status"] isEqualToString:@"ok"]) {
        return NO;
    }
    NSSet<NSString *> *allowedKeys = [NSSet setWithArray:@[
        @"status",
        @"pkDrawingData",
        @"previewPNG",
        @"bounds",
        @"strokeCount",
        @"pointCount",
        @"shapeCount",
        @"shapePersistence",
        @"warnings",
    ]];
    if (![[NSSet setWithArray:result.allKeys] isSubsetOfSet:allowedKeys]) {
        return NO;
    }

    NSData *pkData = paperKitDecodeBase64(result[@"pkDrawingData"], kMaxPaperKitPKDrawingBytes);
    NSData *preview = paperKitDecodeBase64(result[@"previewPNG"], kMaxPaperKitPreviewBytes);
    if (!pkData || !preview) {
        return NO;
    }

    NSDictionary *boundsValue = [result[@"bounds"] isKindOfClass:[NSDictionary class]] ? result[@"bounds"] : nil;
    NSSet<NSString *> *boundsKeys = [NSSet setWithArray:@[@"x", @"y", @"width", @"height"]];
    if (!boundsValue || ![[NSSet setWithArray:boundsValue.allKeys] isEqualToSet:boundsKeys]) {
        return NO;
    }
    for (NSString *key in boundsKeys) {
        if (!paperKitJSONNumber(boundsValue[key]) || !isfinite([boundsValue[key] doubleValue])) {
            return NO;
        }
    }
    CGRect bounds = CGRectMake(
        [boundsValue[@"x"] doubleValue],
        [boundsValue[@"y"] doubleValue],
        [boundsValue[@"width"] doubleValue],
        [boundsValue[@"height"] doubleValue]);
    NSUInteger expectedPreviewWidth = 0;
    NSUInteger expectedPreviewHeight = 0;
    if (!isfinite(CGRectGetMaxX(bounds)) || !isfinite(CGRectGetMaxY(bounds)) ||
        !paperKitPreviewDimensionsForBounds(bounds, &expectedPreviewWidth, &expectedPreviewHeight)) {
        return NO;
    }

    NSUInteger previewWidth = 0;
    NSUInteger previewHeight = 0;
    if (!paperKitPNGDimensions(preview, &previewWidth, &previewHeight) ||
        previewWidth != expectedPreviewWidth || previewHeight != expectedPreviewHeight) {
        return NO;
    }

    NSError *drawingError = nil;
    PKDrawing *drawing = nil;
    @try {
        drawing = [[PKDrawing alloc] initWithData:pkData error:&drawingError];
    } @catch (__unused NSException *exception) {
        return NO;
    }
    if (!drawing || drawingError || !drawing.strokes.count || CGRectIsEmpty(drawing.bounds) ||
        !isfinite(CGRectGetMinX(drawing.bounds)) || !isfinite(CGRectGetMinY(drawing.bounds)) ||
        !isfinite(CGRectGetMaxX(drawing.bounds)) || !isfinite(CGRectGetMaxY(drawing.bounds)) ||
        !CGRectContainsRect(CGRectInset(bounds, -1.0, -1.0), drawing.bounds)) {
        return NO;
    }

    NSUInteger reportedStrokes = 0;
    NSUInteger reportedPoints = 0;
    NSUInteger reportedShapes = 0;
    if (!paperKitReadCount(result[@"strokeCount"], kMaxSVGStrokes, &reportedStrokes) ||
        !paperKitReadCount(result[@"pointCount"], kMaxSVGPoints, &reportedPoints) ||
        !paperKitReadCount(result[@"shapeCount"], kMaxPaperKitShapes, &reportedShapes) ||
        reportedStrokes != drawing.strokes.count) {
        return NO;
    }
    NSUInteger decodedPoints = 0;
    for (PKStroke *stroke in drawing.strokes) {
        NSUInteger count = stroke.path.count;
        if (!count || count > kMaxSVGPoints - decodedPoints) {
            return NO;
        }
        decodedPoints += count;
    }
    if (decodedPoints != reportedPoints) {
        return NO;
    }

    // A drawing of strokes alone may leave "shapes" out; anything but an array is still refused.
    id shapesValue = drawingSpec[@"shapes"];
    NSArray *inputShapes = shapesValue == nil
        ? @[]
        : ([shapesValue isKindOfClass:[NSArray class]] ? shapesValue : nil);
    if (!inputShapes || inputShapes.count != reportedShapes) {
        return NO;
    }
    NSString *shapePersistence = [result[@"shapePersistence"] isKindOfClass:[NSString class]]
        ? result[@"shapePersistence"]
        : nil;
    NSString *expectedPersistence = reportedShapes ? @"stroke-fallback" : @"n/a";
    if (![shapePersistence isEqualToString:expectedPersistence]) {
        return NO;
    }

    NSArray *warnings = result[@"warnings"];
    if (warnings != nil) {
        if (![warnings isKindOfClass:[NSArray class]] || warnings.count > 32) {
            return NO;
        }
        for (id warning in warnings) {
            if (![warning isKindOfClass:[NSString class]] || [warning length] > 512) {
                return NO;
            }
        }
    }

    if (drawingOut) *drawingOut = drawing;
    if (previewOut) *previewOut = preview;
    if (boundsOut) *boundsOut = bounds;
    if (shapePersistenceOut) *shapePersistenceOut = shapePersistence;
    if (warningsOut) *warningsOut = warnings ?: @[];
    return YES;
}

static void setPaperInkFlagsForStrokes(id attachment, NSArray<NSDictionary *> *strokes) {
    id model = NCInstance0(attachment, @selector(paperBundleModel));
    if (!model) {
        model = NCInstance0(attachment, @selector(attachmentModel));
    }
    if (!model) {
        return;
    }
    BOOL needs2022 = NO, needs2023 = NO, needsSpring2024 = NO, needs2025 = NO;
    for (NSDictionary *stroke in strokes) {
        NSString *ink = stroke[@"inkType"];
        if ([ink isEqualToString:@"com.apple.ink.monoline"] || [ink isEqualToString:@"com.apple.ink.fountainPen"]) {
            needs2022 = YES;
        }
        if ([ink isEqualToString:@"com.apple.ink.watercolor"] || [ink isEqualToString:@"com.apple.ink.crayon"]) {
            needs2023 = YES;
        }
        if ([ink isEqualToString:@"com.apple.ink.reed"]) {
            needsSpring2024 = YES;
            needs2025 = YES;
        }
    }
    if (needs2022) {
        NCInstanceVoidBOOL(model, @selector(setPaperHasNewInks2022:), YES);
    }
    if (needs2023) {
        NCInstanceVoidBOOL(model, @selector(setPaperHasNewInks2023:), YES);
    }
    if (needsSpring2024) {
        NCInstanceVoidBOOL(model, @selector(setPaperHasNewInksSpring2024:), YES);
    }
    if (needs2025) {
        NCInstanceVoidBOOL(model, @selector(setPaperHasNewInks2025:), YES);
    }
}

static BOOL paperKitValidFallbackColor(id value) {
    if (![value isKindOfClass:[NSDictionary class]]) {
        return NO;
    }
    NSDictionary *color = value;
    for (NSString *key in @[@"red", @"green", @"blue"]) {
        NSUInteger component = 0;
        if (!paperKitReadCount(color[key], 255, &component)) {
            return NO;
        }
    }
    if (!paperKitJSONNumber(color[@"alpha"])) {
        return NO;
    }
    double alpha = [color[@"alpha"] doubleValue];
    return isfinite(alpha) && alpha >= 0 && alpha <= 1;
}

static BOOL paperKitFallbackStrokesArePrevalidated(NSArray *strokes) {
    if (![strokes isKindOfClass:[NSArray class]] ||
        !strokes.count || strokes.count > kMaxSVGStrokes) {
        return NO;
    }
    static NSSet<NSString *> *supportedInks;
    static dispatch_once_t supportedInksOnce;
    dispatch_once(&supportedInksOnce, ^{
        supportedInks = [NSSet setWithArray:@[
            @"com.apple.ink.pen",
            @"com.apple.ink.pencil",
            @"com.apple.ink.marker",
            @"com.apple.ink.monoline",
            @"com.apple.ink.fountainPen",
            @"com.apple.ink.watercolor",
            @"com.apple.ink.crayon",
            @"com.apple.ink.reed",
        ]];
    });
    NSUInteger totalPoints = 0;
    for (id strokeValue in strokes) {
        if (![strokeValue isKindOfClass:[NSDictionary class]]) {
            return NO;
        }
        NSDictionary *stroke = strokeValue;
        if (![stroke[@"inkType"] isKindOfClass:[NSString class]] ||
            ![supportedInks containsObject:stroke[@"inkType"]] ||
            !paperKitValidFallbackColor(stroke[@"color"]) ||
            !paperKitJSONNumber(stroke[@"width"])) {
            return NO;
        }
        double width = [stroke[@"width"] doubleValue];
        if (!isfinite(width) || width <= 0 || width > (double)kMaxPaperKitPreviewDimension) {
            return NO;
        }
        if (stroke[@"opacity"] != nil) {
            if (!paperKitJSONNumber(stroke[@"opacity"])) {
                return NO;
            }
            double opacity = [stroke[@"opacity"] doubleValue];
            if (!isfinite(opacity) || opacity < 0 || opacity > 1) {
                return NO;
            }
        }
        NSArray *points = [stroke[@"points"] isKindOfClass:[NSArray class]] ? stroke[@"points"] : nil;
        if (!points.count) {
            return NO;
        }
        NSUInteger effectivePointCount = MAX(points.count, 2);
        if (effectivePointCount > kMaxSVGPoints - totalPoints) {
            return NO;
        }
        totalPoints += effectivePointCount;
        for (id pointValue in points) {
            if (![pointValue isKindOfClass:[NSDictionary class]]) {
                return NO;
            }
            NSDictionary *point = pointValue;
            if (!paperKitJSONNumber(point[@"x"]) || !paperKitJSONNumber(point[@"y"])) {
                return NO;
            }
            double x = [point[@"x"] doubleValue];
            double y = [point[@"y"] doubleValue];
            if (!isfinite(x) || !isfinite(y) ||
                fabs(x) > kMaxDrawingCoordinateMagnitude ||
                fabs(y) > kMaxDrawingCoordinateMagnitude) {
                return NO;
            }
            if (point[@"width"] != nil) {
                if (!paperKitJSONNumber(point[@"width"])) {
                    return NO;
                }
                double pointWidth = [point[@"width"] doubleValue];
                if (!isfinite(pointWidth) || pointWidth <= 0 ||
                    pointWidth > (double)kMaxPaperKitPreviewDimension) {
                    return NO;
                }
            }
            if (point[@"opacity"] != nil) {
                if (!paperKitJSONNumber(point[@"opacity"])) {
                    return NO;
                }
                double opacity = [point[@"opacity"] doubleValue];
                if (!isfinite(opacity) || opacity < 0 || opacity > 1) {
                    return NO;
                }
            }
        }
    }
    return YES;
}

static BOOL paperKitFallbackBounds(PKDrawing *drawing, CGRect *boundsOut) {
    if (!drawing || CGRectIsEmpty(drawing.bounds)) {
        return NO;
    }
    CGRect bounds = drawing.bounds;
    bounds = CGRectInset(bounds, -8, -8);
    if (CGRectGetWidth(bounds) < 32) {
        bounds = CGRectInset(bounds, -(32 - CGRectGetWidth(bounds)) / 2.0, 0);
    }
    if (CGRectGetHeight(bounds) < 32) {
        bounds = CGRectInset(bounds, 0, -(32 - CGRectGetHeight(bounds)) / 2.0);
    }
    if (!paperKitPreviewDimensionsForBounds(bounds, NULL, NULL)) {
        return NO;
    }
    if (boundsOut) *boundsOut = bounds;
    return YES;
}

static NSData *pngDataFromPKDrawing(PKDrawing *drawing) {
    CGRect bounds = CGRectZero;
    if (!paperKitFallbackBounds(drawing, &bounds)) {
        return nil;
    }
    NSUInteger previewWidth = 0;
    NSUInteger previewHeight = 0;
    if (!paperKitPreviewDimensionsForBounds(bounds, &previewWidth, &previewHeight)) {
        return nil;
    }
    NSImage *image = [drawing imageFromRect:bounds scale:2.0];
    if (!image) {
        return nil;
    }
    NSBitmapImageRep *rep = nil;
    for (NSImageRep *candidate in image.representations) {
        if ([candidate isKindOfClass:[NSBitmapImageRep class]]) {
            rep = (NSBitmapImageRep *)candidate;
            break;
        }
    }
    if (!rep) {
        rep = [NSBitmapImageRep imageRepWithData:image.TIFFRepresentation];
    }
    if (!rep) {
        return nil;
    }
    NSData *png = [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
    NSUInteger pngWidth = 0;
    NSUInteger pngHeight = 0;
    if (!png.length || png.length > kMaxPaperKitPreviewBytes ||
        !paperKitPNGDimensions(png, &pngWidth, &pngHeight) ||
        pngWidth != previewWidth || pngHeight != previewHeight) {
        return nil;
    }
    return png;
}

static NSString *paperBundlePathForAttachment(id attachment) {
    id model = NCInstance0(attachment, @selector(paperBundleModel));
    if (!model) {
        model = NCInstance0(attachment, @selector(attachmentModel));
    }
    NSURL *url = NCInstance0(model, @selector(paperBundleURL));
    return url.path.length ? url.path : nil;
}

static id createClassicDrawingAttachment(id note, PKDrawing *drawing) {
    if (!NCResponds(note, @selector(addInlineDrawingAttachmentWithAnalytics:))) {
        return nil;
    }
    id attachment = NCCreateClassicDrawingAttachment(note);
    if (!attachment) {
        return nil;
    }
    id inlineModel = NCInstance0(attachment, @selector(inlineDrawingModel));
    if (inlineModel && NCResponds(inlineModel, @selector(setHandwritingRecognitionDrawing:))) {
        NCInstanceVoid1(inlineModel, @selector(setHandwritingRecognitionDrawing:), drawing);
    } else {
        NSData *pkData = drawing.dataRepresentation;
        if (pkData.length && NCResponds(attachment, @selector(setMergeableData:))) {
            NCInstanceVoid1(attachment, @selector(setMergeableData:), pkData);
        } else if (pkData.length && [attachment respondsToSelector:@selector(setValue:forKey:)]) {
            @try {
                [attachment setValue:pkData forKey:@"mergeableData"];
            } @catch (__unused NSException *exception) {
            }
        }
    }
    return attachment;
}

static void handleAddPaper(NSDictionary *cmd, id context) {
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]]
        ? cmd[@"identifier"]
        : nil;
    BOOL created = !identifier.length;
    NSDictionary *drawingSpec = cmd[@"drawing"];
    if (![drawingSpec isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"Drawing spec must be an object");
    }
    // A key may be left out, but one that is present must be an array. A JSON
    // null or a string is the caller's mistake, so it is refused here, before
    // the drawing child runs.
    for (NSString *key in @[@"strokes", @"shapes"]) {
        id value = drawingSpec[key];
        if (value && ![value isKindOfClass:[NSArray class]]) {
            failWithCode(@"invalid_request",
                         [NSString stringWithFormat:@"Drawing spec \"%@\" must be an array", key]);
        }
    }
    NSArray *inputStrokes = [drawingSpec[@"strokes"] isKindOfClass:[NSArray class]] ? drawingSpec[@"strokes"] : @[];
    NSArray *inputShapes = [drawingSpec[@"shapes"] isKindOfClass:[NSArray class]] ? drawingSpec[@"shapes"] : @[];
    if (!inputStrokes.count && !inputShapes.count) {
        failWithCode(@"invalid_request", @"Drawing spec contained no strokes or shapes");
    }

    NCPaperKitCreateFailure createFailure = NCPaperKitCreateFailureNone;
    NSDictionary *createResult = callPaperKitCreate(drawingSpec, &createFailure);
    PKDrawing *drawing = nil;
    NSData *previewPNG = nil;
    CGRect previewBounds = CGRectZero;
    NSString *shapePersistence = nil;
    NSMutableArray<NSString *> *warnings = [NSMutableArray array];

    if (createResult) {
        NSArray<NSString *> *childWarnings = nil;
        if (!validatedPaperKitCreateResult(
                createResult,
                drawingSpec,
                &drawing,
                &previewPNG,
                &previewBounds,
                &shapePersistence,
                &childWarnings)) {
            failWithCode(@"paperkit_output_invalid", @"PaperKit helper returned invalid output");
        }
        [warnings addObjectsFromArray:childWarnings];
    } else if (createFailure == NCPaperKitCreateFailureHelperUnavailable) {
        if (inputShapes.count) {
            failWithCode(
                @"paperkit_helper_unavailable",
                @"The PaperKit helper is needed to convert drawing shapes; run ./install.sh on macOS 27 with Xcode 27"
            );
        }
        if (!paperKitFallbackStrokesArePrevalidated(inputStrokes)) {
            failWithCode(@"invalid_request", @"Drawing strokes failed validation");
        }
        drawing = pkDrawingFromStrokes(inputStrokes);
        NSData *drawingData = drawing.dataRepresentation;
        previewPNG = pngDataFromPKDrawing(drawing);
        if (!drawing || !drawing.strokes.count || !drawingData.length ||
            drawingData.length > kMaxPaperKitPKDrawingBytes || !previewPNG.length ||
            !paperKitFallbackBounds(drawing, &previewBounds)) {
            failWithCode(@"paperkit_render_failed", @"PaperKit could not render the drawing");
        }
        shapePersistence = @"n/a";
    } else {
        switch (createFailure) {
            case NCPaperKitCreateFailureInvalidDrawing:
                failWithCode(@"invalid_request", @"PaperKit rejected the drawing");
                break;
            case NCPaperKitCreateFailureTimeout:
                failWithCode(@"paperkit_timeout", @"PaperKit helper exceeded the 15-second limit");
                break;
            case NCPaperKitCreateFailureOutputTooLarge:
                failWithCode(@"paperkit_output_too_large", @"PaperKit helper output exceeded its limit");
                break;
            case NCPaperKitCreateFailureMalformedOutput:
                failWithCode(@"paperkit_output_invalid", @"PaperKit helper returned invalid output");
                break;
            case NCPaperKitCreateFailureRenderFailed:
                failWithCode(@"paperkit_render_failed", @"PaperKit could not render the drawing");
                break;
            case NCPaperKitCreateFailureHelperFailed:
            case NCPaperKitCreateFailureNone:
            default:
                failWithCode(@"paperkit_helper_failed", @"PaperKit helper failed before note editing began");
                break;
        }
    }

    id note = resolveOrCreateNote(cmd, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    id destinationFolder = created ? NCInstance0(note, @selector(folder)) : nil;
    NSString *expectedFolderIdentifier = objectIdentifier(destinationFolder);
    NSString *expectedAccountIdentifier = created
        ? objectIdentifier(noteAccount(note))
        : nil;
    if (created &&
        (!expectedFolderIdentifier.length || !expectedAccountIdentifier.length)) {
        failWithCode(
            @"verification_failed",
            @"Could not identify the new note's destination"
        );
    }

    NSString *formatUsed = nil;
    id attachment = nil;
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));

        Class helperClass = NCClass(@"ICPaperAttachmentCreationHelper");
        if (NCClassResponds(helperClass, @selector(createSystemPaperAttachmentWithPKDrawing:inNote:))) {
            attachment = NCCall2(helperClass, @selector(createSystemPaperAttachmentWithPKDrawing:inNote:), drawing, note);
            if (attachment) {
                formatUsed = @"paper";
            }
        }

        if (!attachment) {
            attachment = createClassicDrawingAttachment(note, drawing);
            if (attachment) {
                formatUsed = @"drawing.2";
            }
        }

        if (!attachment) {
            failWithCode(@"internal_error", @"Could not create a drawing attachment");
        }

        setPaperInkFlagsForStrokes(attachment, inputStrokes);

        // Without its glyph the attachment is saved but never shown.
        if (!placeAttachmentGlyph(note, attachment)) {
            [NSException raise:@"NotesctlAttachmentPlacementFailed"
                        format:@"Could not place the attachment glyph"];
        }
        bumpCloudChangeCount(attachment, @"notesctl paper");
        if (previewPNG.length) {
            CGSize size = CGSizeMake(CGRectGetWidth(previewBounds), CGRectGetHeight(previewBounds));
            SEL previewSel = @selector(updateAttachmentPreviewImageWithImageData:size:scale:appearanceType:scaleWhenDrawing:metadata:sendNotification:);
            if (NCResponds(attachment, previewSel)) {
                @try {
                    // Rides in the attachment's record when its model syncs previews;
                    // never bump it (see bumpCloudChangeCount()).
                    ((id (*)(id, SEL, id, CGSize, double, unsigned long long, BOOL, id, BOOL))objc_msgSend)(
                        attachment, previewSel, previewPNG, size, 2.0, 0ULL, YES, nil, NO);
                } @catch (__unused NSException *exception) {
                }
            }
        }

        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
            ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, created);
        }
        stampNoteDates(note, NO);
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not add paper drawing", exception);
    }

    NSMutableDictionary *resp = [NSMutableDictionary dictionaryWithObject:
        (created ? @"created" : @"updated") forKey:@"status"];
    resp[@"created"] = @(created);
    NSString *noteID = objectIdentifier(note);
    if (noteID.length) {
        resp[@"identifier"] = noteID;
    }
    NSString *attachmentID = objectIdentifier(attachment);
    if (attachmentID.length) {
        resp[@"attachmentIdentifier"] = attachmentID;
    }
    NSString *uti = NCInstance0(attachment, @selector(typeUTI));
    if ([uti isKindOfClass:[NSString class]] && uti.length) {
        resp[@"typeUTI"] = uti;
    }
    if (formatUsed.length) {
        resp[@"format"] = formatUsed;
    }
    NSString *bundlePath = paperBundlePathForAttachment(attachment);
    if (bundlePath.length) {
        resp[@"bundlePath"] = bundlePath;
    }
    resp[@"strokeCount"] = @(drawing.strokes.count);
    resp[@"shapeCount"] = @(inputShapes.count);
    if (shapePersistence.length) {
        resp[@"shapePersistence"] = shapePersistence;
    }
    if (warnings.count) {
        resp[@"warnings"] = warnings;
    }
    if (created) {
        NSDictionary *destination = verifyFreshNoteDestination(
            noteID,
            expectedFolderIdentifier,
            expectedAccountIdentifier
        );
        NSString *destinationError = [destination[@"error"]
            isKindOfClass:[NSString class]] ? destination[@"error"] : nil;
        if (destinationError.length) {
            output(@{
                @"status": @"error",
                @"code": @"verification_failed",
                @"message": destinationError,
                @"identifier": noteID ?: @"",
                @"attachmentIdentifier": objectIdentifier(attachment) ?: @"",
                @"committed": @YES,
                @"indeterminate": @YES,
            });
            exit(1);
        }
        [resp addEntriesFromDictionary:destination];
    }
    output(resp);
}

static NSString *persistLinkPreviewsAfterCommit(
    id context,
    NSArray *attachments,
    NSArray<NSURL *> *urls
);

static void handleAddURLAttachment(NSDictionary *cmd, id context) {
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]]
        ? cmd[@"identifier"]
        : nil;
    BOOL created = !identifier.length;
    NSString *urlString = cmd[@"url"];
    if (![urlString isKindOfClass:[NSString class]] || urlString.length == 0) {
        failWithCode(@"invalid_request", @"url is required");
    }
    NSURL *url = NCValidatedExternalURL(urlString, YES);
    if (!url) {
        failWithCode(@"invalid_request", @"url is invalid");
    }

    id note = resolveOrCreateNote(cmd, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    if (!NCResponds(note, @selector(addURLAttachmentWithURL:))) {
        failWithCode(@"internal_error", @"ICNote does not support addURLAttachmentWithURL:");
    }
    id destinationFolder = created ? NCInstance0(note, @selector(folder)) : nil;
    NSString *expectedFolderIdentifier = objectIdentifier(destinationFolder);
    NSString *expectedAccountIdentifier = created
        ? objectIdentifier(noteAccount(note))
        : nil;
    if (created &&
        (!expectedFolderIdentifier.length || !expectedAccountIdentifier.length)) {
        failWithCode(
            @"verification_failed",
            @"Could not identify the new note's destination"
        );
    }

    id attachment = nil;
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        attachment = ((id (*)(id, SEL, id))objc_msgSend)(note, @selector(addURLAttachmentWithURL:), url);
        // Without its glyph the attachment is saved but never shown.
        if (!placeAttachmentGlyph(note, attachment)) {
            [NSException raise:@"NotesctlAttachmentPlacementFailed"
                        format:@"Could not place the attachment glyph"];
        }
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
            ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, created);
        }
        stampNoteDates(note, NO);
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not add URL attachment", exception);
    }
    NSString *previewWarning = persistLinkPreviewsAfterCommit(context, @[attachment], @[url]);
    NSMutableDictionary *resp = [NSMutableDictionary dictionaryWithObject:
        (created ? @"created" : @"updated") forKey:@"status"];
    if (previewWarning.length) {
        resp[@"warnings"] = @[previewWarning];
    }
    resp[@"created"] = @(created);
    NSString *nid = objectIdentifier(note);
    if (nid.length) {
        resp[@"identifier"] = nid;
    }
    if (created) {
        NSDictionary *destination = verifyFreshNoteDestination(
            nid,
            expectedFolderIdentifier,
            expectedAccountIdentifier
        );
        NSString *destinationError = [destination[@"error"]
            isKindOfClass:[NSString class]] ? destination[@"error"] : nil;
        if (destinationError.length) {
            output(@{
                @"status": @"error",
                @"code": @"verification_failed",
                @"message": destinationError,
                @"identifier": nid ?: @"",
                @"committed": @YES,
                @"indeterminate": @YES,
            });
            exit(1);
        }
        [resp addEntriesFromDictionary:destination];
    }
    output(resp);
}

// Build the single U+FFFC "object replacement" glyph that carries an
// NSAttachment=ICTTAttachment referencing `attachment`. Real notes encode block
// attachments exactly this way (verified against the live store). Returns nil if
// the ICTTAttachment cannot be constructed. Shared by the standalone attachment
// actions and compose_note so ordered insertion is possible.
static NSAttributedString *attachmentGlyphAttributedString(id attachment) {
    if (!attachment) {
        return nil;
    }
    NSString *attID = objectIdentifier(attachment);
    NSString *uti = NCInstance0(attachment, @selector(typeUTI));
    if (![uti isKindOfClass:[NSString class]] || uti.length == 0) {
        uti = @"public.url";
    }
    Class ttClass = NCClass(@"ICTTAttachment");
    if (!ttClass || attID.length == 0) {
        return nil;
    }
    id tt = ((id (*)(id, SEL))objc_msgSend)([ttClass alloc], @selector(init));
    if (NCResponds(tt, @selector(setAttachmentIdentifier:))) {
        NCInstanceVoid1(tt, @selector(setAttachmentIdentifier:), attID);
    }
    if (NCResponds(tt, @selector(setAttachmentUTI:))) {
        NCInstanceVoid1(tt, @selector(setAttachmentUTI:), uti);
    }
    NSMutableDictionary *attrs = [NSMutableDictionary dictionary];
    attrs[@"NSAttachment"] = tt;
    id style = newParagraphStyle(kTTStyleBody, nil);
    if (style) {
        attrs[kTTStyleAttribute] = style;
    }
    attrs[@"TTTimestamp"] = @((NSInteger)[[NSDate date] timeIntervalSince1970]);
    return [[NSAttributedString alloc] initWithString:@"\uFFFC" attributes:attrs];
}

// A created ICAttachment is counted by Notes ("1 web link") but stays invisible
// unless a U+FFFC glyph carrying an NSAttachment=ICTTAttachment is inserted into
// the note text. Real notes encode block attachments exactly this way (verified
// against the live store). Place the glyph on its own line at the end of the note.
static BOOL placeAttachmentGlyph(id note, id attachment) {
    if (!note || !attachment) {
        return NO;
    }
    @try {
        // Skip if Notes already positioned it (rangeForAttachment: returns an
        // NSRange struct, so it must be called with a struct-return cast).
        if (NCResponds(note, @selector(rangeForAttachment:))) {
            NSRange existing = ((NSRange (*)(id, SEL, id))objc_msgSend)(note, @selector(rangeForAttachment:), attachment);
            if (existing.location != NSNotFound && existing.length > 0) {
                return YES;
            }
        }
        NSAttributedString *glyph = attachmentGlyphAttributedString(attachment);
        if (!glyph) {
            return NO;
        }

        id mergeable = NCInstance0(note, @selector(mergeableString));
        if (![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
            return NO;
        }
        id rawString = ((id (*)(id, SEL))objc_msgSend)(mergeable, @selector(string));
        NSUInteger len = [rawString respondsToSelector:@selector(length)] ? [rawString length] : 0;
        // Block attachment goes on its own line: close the open last
        // paragraph with its own style, or reuse the empty line after a
        // final break, then the glyph.
        NSMutableAttributedString *insertion = [[NSMutableAttributedString alloc] init];
        NSAttributedString *existing = mergeableAttributedStringContent(mergeable);
        if (existing.length == len) {
            [insertion appendAttributedString:paragraphBreakClosingBody(existing)];
        } else if (len > 0) {
            [insertion appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
        }
        [insertion appendAttributedString:glyph];
        ((void (*)(id, SEL, NSRange, id))objc_msgSend)(mergeable, @selector(replaceCharactersInRange:withAttributedString:), NSMakeRange(len, 0), insertion);
        return YES;
    } @catch (__unused NSException *exception) {
        return NO;
    }
}

static NSString *editDigestBytes(const unsigned char *digest, NSUInteger length);
static NSDictionary *editDigestRegularFilePath(NSString *path);
static int editOpenRegularFile(NSString *path, NSString **errorOut);
static NSString *storedAttachmentFilename(NSString *filename);
static NSDictionary *editStageAttachmentFile(
    NSDictionary *block,
    NSString *sourcePath,
    int sourceDescriptor,
    NSString **stagingDirectoryInOut,
    NSString **errorOut
);
static BOOL editRemoveStagingDirectory(NSString *path, NSString **errorOut);
static id editCreateStagedFileAttachment(
    id note,
    NSDictionary *expectation,
    NSMutableArray<NSString *> *warnings
);
static BOOL editAttachmentOwnedByNote(id attachment, id note);
static BOOL editVerifyFileAttachment(
    id attachment,
    NSDictionary *expectation,
    BOOL requirePersistedCopy,
    NSString **errorOut
);

static NSDictionary *digestData(NSData *data) {
    if (![data isKindOfClass:[NSData class]]) {
        return nil;
    }
    CC_SHA256_CTX sha;
    CC_SHA256_Init(&sha);
    const unsigned char *bytes = data.bytes;
    NSUInteger remaining = data.length;
    while (remaining > 0) {
        CC_LONG chunk = (CC_LONG)MIN(remaining, (NSUInteger)UINT32_MAX);
        CC_SHA256_Update(&sha, bytes, chunk);
        bytes += chunk;
        remaining -= chunk;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &sha);
    return @{
        @"size": @(data.length),
        @"sha256": editDigestBytes(digest, CC_SHA256_DIGEST_LENGTH),
    };
}

static NSDictionary *verifyStandaloneAttachment(
    NSString *noteIdentifier,
    NSString *attachmentIdentifier,
    NSString *expectedUTI,
    NSString *expectedFilename,
    NSNumber *expectedSize,
    NSString *expectedSha256,
    NSDictionary *fileExpectation
);

static NSData *dataFromPasteboard(
    NSString **filenameOut,
    NSString **utiOut,
    NSString **errorOut
) {
    if (gCopyStoreDir.length &&
        [[[[NSProcessInfo processInfo] environment]
            objectForKey:@"NOTESCTL_PRIVATE_TEST_EMPTY_PASTEBOARD"]
            isEqualToString:@"1"]) {
        if (errorOut) {
            *errorOut = @"Pasteboard is empty";
        }
        return nil;
    }
    NSPasteboard *pasteboard = [NSPasteboard generalPasteboard];
    if (!pasteboard) {
        if (errorOut) {
            *errorOut = @"Pasteboard is unavailable";
        }
        return nil;
    }

    NSArray *types = pasteboard.types;
    if (!types.count) {
        if (errorOut) {
            *errorOut = @"Pasteboard is empty";
        }
        return nil;
    }

    for (NSString *type in types) {
        NSData *data = [pasteboard dataForType:type];
        if (data.length) {
            if (filenameOut) {
                NSString *name = [pasteboard stringForType:NSPasteboardTypeFileURL];
                if (name.length) {
                    *filenameOut = [[NSURL URLWithString:name] lastPathComponent];
                }
                if (!*filenameOut || ![*filenameOut length]) {
                    *filenameOut = @"pasteboard-data";
                }
            }
            if (utiOut) {
                *utiOut = type;
            }
            return data;
        }
    }
    if (errorOut) {
        *errorOut = @"Pasteboard does not contain readable data";
    }
    return nil;
}

static void handleAddAttachment(NSDictionary *cmd, id context) {
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]]
        ? cmd[@"identifier"]
        : nil;
    BOOL created = !identifier.length;
    id note = resolveOrCreateNote(cmd, context);
    id destinationFolder = created ? NCInstance0(note, @selector(folder)) : nil;
    NSString *expectedFolderIdentifier = objectIdentifier(destinationFolder);
    NSString *expectedAccountIdentifier = created
        ? objectIdentifier(noteAccount(note))
        : nil;
    if (created &&
        (!expectedFolderIdentifier.length || !expectedAccountIdentifier.length)) {
        failWithCode(
            @"verification_failed",
            @"Could not identify the new note's destination"
        );
    }

    NSString *filePath = [cmd[@"filePath"] isKindOfClass:[NSString class]] ? cmd[@"filePath"] : nil;
    id fromPasteboardValue = cmd[@"fromPasteboard"];
    if (fromPasteboardValue != nil && !NCIsJSONBoolean(fromPasteboardValue)) {
        failWithCode(@"invalid_request", @"fromPasteboard must be a boolean");
    }
    BOOL fromPasteboard = [fromPasteboardValue boolValue];
    if (filePath.length && fromPasteboard) {
        failWithCode(@"invalid_request", @"Specify either filePath or fromPasteboard, not both");
    }
    if (!filePath.length && !fromPasteboard) {
        failWithCode(@"invalid_request", @"filePath or fromPasteboard is required");
    }

    NSString *filename = [cmd[@"filename"] isKindOfClass:[NSString class]] ? cmd[@"filename"] : nil;
    if (filename.length && !isLiteralPathComponent(filename)) {
        failWithCode(@"invalid_request", @"filename must be one safe path component of at most 255 UTF-8 bytes");
    }
    NSString *uti = [cmd[@"uti"] isKindOfClass:[NSString class]] ? cmd[@"uti"] : nil;
    NSString *resolvedName = nil;
    NSString *expectedUTI = nil;
    NSNumber *expectedSize = nil;
    NSString *expectedSha256 = nil;
    NSDictionary *fileExpectation = nil;
    NSString *stagingDirectory = nil;
    id attachment = nil;
    BOOL editing = NO;

    @try {
        if (filePath.length) {
            if (![filePath isAbsolutePath]) {
                failWithCode(@"invalid_request", @"filePath must be absolute");
            }
            NSString *sourceError = nil;
            int sourceDescriptor = editOpenRegularFile(filePath, &sourceError);
            if (sourceDescriptor < 0) {
                failWithCode(
                    @"invalid_request",
                    sourceError ?:
                        @"filePath must name a stable, readable regular file"
                );
            }
            fileExpectation = editStageAttachmentFile(
                cmd,
                filePath,
                sourceDescriptor,
                &stagingDirectory,
                &sourceError
            );
            close(sourceDescriptor);
            if (!fileExpectation) {
                NSString *cleanupError = nil;
                (void)editRemoveStagingDirectory(
                    stagingDirectory, &cleanupError
                );
                stagingDirectory = nil;
                failWithCode(
                    @"invalid_request",
                    cleanupError.length
                        ? [NSString stringWithFormat:
                            @"%@; attachment staging cleanup failed: %@",
                            sourceError ?: @"Could not stage attachment source",
                            cleanupError]
                        : (sourceError ?: @"Could not stage attachment source")
                );
            }
            resolvedName = fileExpectation[@"expectedFilename"];
            expectedUTI = fileExpectation[@"expectedUti"];
            expectedSize = fileExpectation[@"expectedSize"];
            expectedSha256 = fileExpectation[@"expectedSha256"];
            NSMutableArray<NSString *> *creationWarnings =
                [NSMutableArray array];
            attachment = editCreateStagedFileAttachment(
                note, fileExpectation, creationWarnings
            );
            if (!attachment || creationWarnings.count) {
                [NSException raise:@"NotesctlAttachmentCreationFailed"
                            format:@"%@",
                    creationWarnings.firstObject ?:
                        @"Native staged attachment factory returned nil"];
            }
            NCInstanceVoid0(note, @selector(beginEditing));
            editing = YES;
        } else {
            NSString *pasteboardName = nil;
            NSString *pasteboardUTI = nil;
            NSString *pasteboardError = nil;
            NSData *data = dataFromPasteboard(
                &pasteboardName, &pasteboardUTI, &pasteboardError
            );
            if (!data) {
                failWithCode(
                    @"invalid_request",
                    pasteboardError ?: @"Pasteboard does not contain readable data"
                );
            }
            NSString *resolvedUTI = uti.length ? uti : pasteboardUTI;
            resolvedName = storedAttachmentFilename(filename.length ? filename : pasteboardName);
            if (!resolvedUTI.length) {
                resolvedUTI = @"public.data";
            }
            expectedUTI = resolvedUTI;
            NSDictionary *sourceDigest = digestData(data);
            expectedSize = sourceDigest[@"size"];
            expectedSha256 = sourceDigest[@"sha256"];
            NCInstanceVoid0(note, @selector(beginEditing));
            editing = YES;
            attachment = NCCreateDataAttachment(note, resolvedUTI, data, resolvedName);
        }
        if (!attachment) {
            [NSException raise:@"NotesctlAttachmentCreationFailed"
                        format:@"Native attachment factory returned nil"];
        }
        if (fileExpectation) {
            NSMutableDictionary *identifiedExpectation =
                [fileExpectation mutableCopy];
            identifiedExpectation[@"identifier"] = objectIdentifier(attachment);
            fileExpectation = identifiedExpectation;
            NSString *fileError = nil;
            if (!editAttachmentOwnedByNote(attachment, note) ||
                !editVerifyFileAttachment(
                    attachment, fileExpectation, NO, &fileError)) {
                [NSException raise:@"NotesctlAttachmentVerificationFailed"
                            format:@"%@",
                    fileError ?:
                        @"Staged attachment failed native ownership verification"];
            }
        }
        if (!placeAttachmentGlyph(note, attachment)) {
            [NSException raise:@"NotesctlAttachmentPlacementFailed"
                        format:@"Could not place one native attachment glyph"];
        }
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
    } @catch (NSException *exception) {
        @try {
            if (editing) {
                NCInstanceVoid0(note, @selector(endEditing));
                editing = NO;
            }
            if (attachment) {
                NCInstanceVoid0(attachment, @selector(deleteAttachmentPreviewImages));
                NCInstanceVoid0(attachment, @selector(deleteExportableMedia));
                NCInstanceVoid0(attachment, @selector(removeTemporaryPaperBundle));
            }
            if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                [(NSManagedObjectContext *)context rollback];
            }
            (void)editRemoveStagingDirectory(stagingDirectory, nil);
            stagingDirectory = nil;
        } @catch (__unused NSException *cleanupException) {
        }
        failException(@"Could not add attachment", exception);
    } @finally {
        if (editing) {
            @try {
                NCInstanceVoid0(note, @selector(endEditing));
            } @catch (__unused NSException *endException) {
            }
        }
    }

    NSString *cleanupError = nil;
    if (!editRemoveStagingDirectory(stagingDirectory, &cleanupError)) {
        @try {
            if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                editCleanupInsertedObjects(
                    (NSManagedObjectContext *)context
                );
                [(NSManagedObjectContext *)context rollback];
            }
        } @catch (__unused NSException *cleanupException) {
        }
        failWithCode(
            @"materialization_failed",
            [NSString stringWithFormat:
                @"Attachment staging cleanup failed: %@",
                cleanupError ?: @"unknown cleanup error"]
        );
    }
    stagingDirectory = nil;

    @try {
        bumpCloudChangeCount(attachment, @"notesctl add_attachment");
        stampNoteDates(note, NO);
        bumpCloudChangeCount(note, @"notesctl add_attachment");
        saveContext(context);
    } @catch (NSException *exception) {
        @try {
            if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                editCleanupInsertedObjects(
                    (NSManagedObjectContext *)context
                );
                [(NSManagedObjectContext *)context rollback];
            }
        } @catch (__unused NSException *cleanupException) {
        }
        failException(@"Could not add attachment", exception);
    }

    NSString *noteID = objectIdentifier(note);
    NSString *attachmentID = objectIdentifier(attachment);
    NSDictionary *verified = verifyStandaloneAttachment(
        noteID,
        attachmentID,
        expectedUTI,
        resolvedName,
        expectedSize,
        expectedSha256,
        fileExpectation
    );
    NSString *verificationError = [verified[@"error"] isKindOfClass:[NSString class]]
        ? verified[@"error"]
        : nil;
    if (verificationError.length) {
        output(@{
            @"status": @"error",
            @"code": @"verification_failed",
            @"message": verificationError,
            @"identifier": noteID ?: @"",
            @"attachmentIdentifier": attachmentID ?: @"",
            @"committed": @YES,
            @"indeterminate": @YES,
        });
        exit(1);
    }
    NSMutableDictionary *response = [verified mutableCopy];
    if (created) {
        NSDictionary *destination = verifyFreshNoteDestination(
            noteID,
            expectedFolderIdentifier,
            expectedAccountIdentifier
        );
        NSString *destinationError = [destination[@"error"]
            isKindOfClass:[NSString class]] ? destination[@"error"] : nil;
        if (destinationError.length) {
            output(@{
                @"status": @"error",
                @"code": @"verification_failed",
                @"message": destinationError,
                @"identifier": noteID ?: @"",
                @"attachmentIdentifier": attachmentID ?: @"",
                @"committed": @YES,
                @"indeterminate": @YES,
            });
            exit(1);
        }
        [response addEntriesFromDictionary:destination];
    }
    response[@"status"] = created ? @"created" : @"updated";
    response[@"created"] = @(created);
    response[@"identifier"] = noteID ?: @"";
    response[@"attachmentIdentifier"] = attachmentID ?: @"";
    output(response);
}

static NSArray<NSNumber *> *boolArray(id value, NSString *field, NSUInteger expectedCount) {
    if (!value || value == [NSNull null]) {
        return @[];
    }
    if (![value isKindOfClass:[NSArray class]]) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must be an array of booleans", field]);
    }
    NSMutableArray<NSNumber *> *result = [NSMutableArray array];
    for (id item in (NSArray *)value) {
        if (!NCIsJSONBoolean(item)) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must contain only booleans", field]);
        }
        [result addObject:item];
    }
    if (expectedCount && result.count && result.count != expectedCount) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ length must match items length", field]);
    }
    return result;
}

static void handleAddChecklist(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    NSArray<NSString *> *items = stringArray(cmd[@"items"], @"items");
    if (!items.count) {
        failWithCode(@"invalid_request", @"items is required");
    }
    // One item is one paragraph: a line break would split it into two rows
    // that share one todo, and U+FFFC would pose as an attachment glyph.
    NSCharacterSet *itemBreaks = [NSCharacterSet characterSetWithCharactersInString:@"\n\r\uFFFC\u2028\u2029"];
    for (NSString *item in items) {
        if ([item rangeOfCharacterFromSet:itemBreaks].location != NSNotFound) {
            failWithCode(@"invalid_request", @"checklist items must be single lines without attachment characters");
        }
    }
    NSString *mode = [cmd[@"mode"] isKindOfClass:[NSString class]] ? cmd[@"mode"] : @"append";
    if (![mode isEqualToString:@"append"] && ![mode isEqualToString:@"replace"]) {
        failWithCode(@"invalid_request", @"mode must be append or replace");
    }
    NSArray<NSNumber *> *checked = boolArray(cmd[@"checked"], @"checked", items.count);

    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);

    id mergeable = noteMergeableString(note);
    if (!mergeable) {
        failWithCode(@"internal_error", @"Could not access note mergeable string");
    }

    // Replace removes every checklist paragraph whole, terminator included,
    // and puts the new list where the first one was, so other content keeps
    // its place. An item holding a tag, mention, link card, or attachment is
    // refused: deleting its glyph would leave the record behind.
    NSMutableIndexSet *removal = [NSMutableIndexSet indexSet];
    if ([mode isEqualToString:@"replace"]) {
        NSAttributedString *existing = mergeableAttributedStringContent(mergeable);
        if (!existing) {
            failWithCode(@"internal_error", @"Could not read note content");
        }
        NSString *existingText = existing.string;
        for (NSValue *value in checklistParagraphRangesInString(existing)) {
            NSRange range = value.rangeValue;
            if ([existingText rangeOfString:@"\uFFFC" options:NSLiteralSearch range:range].location != NSNotFound) {
                failWithCode(
                    @"unsupported_note",
                    @"Checklist replace cannot remove items that hold tags, mentions, links, or attachments; remove those first or append instead"
                );
            }
            [removal addIndexesInRange:range];
        }
        // An unterminated item ends the note. Take the break before its run
        // too, or the paragraph above would keep an empty line after it.
        if (removal.count && removal.lastIndex + 1 == existingText.length &&
            [existingText characterAtIndex:removal.lastIndex] != '\n') {
            __block NSUInteger runStart = removal.lastIndex;
            [removal enumerateRangesWithOptions:NSEnumerationReverse usingBlock:^(NSRange range, BOOL *stop) {
                runStart = range.location;
                *stop = YES;
            }];
            if (runStart > 0 && [existingText characterAtIndex:runStart - 1] == '\n') {
                [removal addIndex:runStart - 1];
            }
        }
    }

    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        [removal enumerateRangesWithOptions:NSEnumerationReverse usingBlock:^(NSRange range, __unused BOOL *stop) {
            if (NCResponds(mergeable, @selector(replaceCharactersInRange:withString:))) {
                NCInstanceVoidReplaceRangeString(mergeable, @selector(replaceCharactersInRange:withString:), range, @"");
            } else if (NCResponds(mergeable, @selector(replaceCharactersInRange:withAttributedString:))) {
                NCInstanceVoidReplaceRange(mergeable, @selector(replaceCharactersInRange:withAttributedString:), range, [[NSAttributedString alloc] initWithString:@""]);
            } else {
                failWithCode(@"internal_error", @"Mergeable string does not support checklist replacement");
            }
        }];
        NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
        NSUInteger insertIndex = removal.count ? MIN(removal.firstIndex, content.length) : content.length;
        NSAttributedString *checklist = buildChecklistAttributedString(items, checked, insertIndex < content.length);
        // A body that does not end in a paragraph break (the normal state after
        // compose append or a tag pill) would absorb the first item into its
        // last paragraph, where it keeps that paragraph's style and cannot be
        // found by check or uncheck. Close that paragraph first.
        NSAttributedString *insertion = checklist;
        if (insertIndex > 0 && [content.string characterAtIndex:insertIndex - 1] != '\n') {
            // The open paragraph may end in a token glyph or the bare space a
            // tag pill leaves behind, which carry no paragraph style, so read
            // the style the way the edit engine does rather than from the
            // last character alone.
            id lastStyle = editOpenLastParagraphStyle(content);
            NSAttributedString *terminator = [[NSAttributedString alloc]
                initWithString:@"\n"
                    attributes:lastStyle ? @{ kTTStyleAttribute: lastStyle } : @{}];
            NSMutableAttributedString *joined = [[NSMutableAttributedString alloc] initWithAttributedString:terminator];
            [joined appendAttributedString:checklist];
            insertion = joined;
        }
        if (NCResponds(mergeable, @selector(insertAttributedString:atIndex:))) {
            NCInstanceVoidAttributedAtIndex(mergeable, @selector(insertAttributedString:atIndex:), insertion, insertIndex);
        } else {
            failWithCode(@"internal_error", @"Mergeable string does not support checklist insertion");
        }
        NCInstanceVoid0(note, @selector(endEditing));
        regenerateAndSaveNote(note, context);
    } @catch (NSException *exception) {
        failException(@"Could not add checklist", exception);
    }
    output(@{ @"status": @"updated" });
}

// The style `show` gives a paragraph: its first styled character's, line
// ending last. A chip can carry no style, and a line ending written by another
// app can carry the next paragraph's.
static id shownParagraphStyle(NSAttributedString *string, NSRange enclosingRange) {
    return editParagraphStyleForRange(string, enclosingRange, enclosingRange);
}

// A checklist item's text as `show` spells it: a soft line break is a "\n".
static NSString *shownChecklistText(NSAttributedString *string, NSRange paragraphRange) {
    return [[string.string substringWithRange:paragraphRange] stringByReplacingOccurrencesOfString:@"\u2028" withString:@"\n"];
}

// Whether `shown` is `itemText` with some text in place of each U+FFFC chip.
// The atomic groups take the first fit for each piece and never retry it: a
// plain ".*" for every chip takes minutes on a changed row with many chips.
static BOOL checklistTextReadsAs(NSString *itemText, NSString *shown) {
    NSString *pattern = [NSRegularExpression escapedPatternForString:itemText];
    pattern = [pattern stringByReplacingOccurrencesOfString:@"\uFFFC([^\uFFFC]*)(?=\uFFFC)"
                                                 withString:@"(?>.*?$1)"
                                                    options:NSRegularExpressionSearch
                                                      range:NSMakeRange(0, pattern.length)];
    pattern = [pattern stringByReplacingOccurrencesOfString:@"\uFFFC" withString:@".*"];
    pattern = [NSString stringWithFormat:@"(?s)\\A%@\\z", pattern];
    return [shown rangeOfString:pattern options:NSRegularExpressionSearch].location != NSNotFound;
}

// Find one checklist item by position or by text. Items are classified by the
// style `show` reads and empty items count, so an index means the same row in
// both. A text match prefers the one item whose text equals the needle,
// ignoring case, and otherwise needs exactly one item containing it; several
// candidates are refused rather than toggling the first.
static NSRange checklistParagraphRangeAtIndex(NSAttributedString *string, NSUInteger targetIndex, NSString *matchText, NSUInteger *foundIndexOut) {
    NSString *fullText = string.string;
    NSMutableArray<NSValue *> *items = [NSMutableArray array];
    [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                 options:NSStringEnumerationByParagraphs
                              usingBlock:^(__unused NSString *substring, NSRange paragraphRange, NSRange enclosingRange, __unused BOOL *stop) {
        if (paragraphStyleValue(shownParagraphStyle(string, enclosingRange)) == kTTStyleChecklist) {
            [items addObject:[NSValue valueWithRange:paragraphRange]];
        }
    }];
    if (!matchText.length) {
        if (targetIndex >= items.count) {
            return NSMakeRange(NSNotFound, 0);
        }
        if (foundIndexOut) {
            *foundIndexOut = targetIndex;
        }
        return items[targetIndex].rangeValue;
    }
    NSCharacterSet *space = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    NSString *needle = [matchText stringByTrimmingCharactersInSet:space];
    if (!needle.length) {
        return NSMakeRange(NSNotFound, 0);
    }
    NSMutableArray<NSNumber *> *exact = [NSMutableArray array];
    NSMutableArray<NSNumber *> *containing = [NSMutableArray array];
    for (NSUInteger index = 0; index < items.count; index++) {
        // Compare the visible text: drop object-replacement glyphs (chips and
        // other inline tokens) and surrounding white space.
        NSString *itemText = shownChecklistText(string, items[index].rangeValue);
        itemText = [itemText stringByReplacingOccurrencesOfString:@"\uFFFC" withString:@""];
        itemText = [itemText stringByTrimmingCharactersInSet:space];
        if ([itemText compare:needle options:NSCaseInsensitiveSearch] == NSOrderedSame) {
            [exact addObject:@(index)];
        } else if ([itemText rangeOfString:needle options:NSCaseInsensitiveSearch].location != NSNotFound) {
            [containing addObject:@(index)];
        }
    }
    NSArray<NSNumber *> *matches = exact.count ? exact : containing;
    if (matches.count > 1) {
        failWithCode(
            @"ambiguous_paragraph",
            [NSString stringWithFormat:
                @"match fits %lu checklist items; use a longer match or the item index",
                (unsigned long)matches.count]
        );
    }
    if (!matches.count) {
        return NSMakeRange(NSNotFound, 0);
    }
    NSUInteger found = matches.firstObject.unsignedIntegerValue;
    if (foundIndexOut) {
        *foundIndexOut = found;
    }
    return items[found].rangeValue;
}

// Serialize an attributed-string attribute value for debug JSON output.
static id jsonSafeAttributeValue(id value) {
    if (!value || value == [NSNull null]) {
        return [NSNull null];
    }
    if ([value isKindOfClass:[NSString class]]) {
        return value;
    }
    if ([value isKindOfClass:[NSNumber class]]) {
        // A saved run can return a flag written as YES as the integer 1 (an
        // underline or strikethrough next to a color), so compare the value
        // rather than how it was boxed.
        return CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID()
            ? @([(NSNumber *)value integerValue])
            : value;
    }
    if ([value isKindOfClass:[NSURL class]]) {
        return [(NSURL *)value absoluteString];
    }
    if ([value isKindOfClass:[NSUUID class]]) {
        return [(NSUUID *)value UUIDString];
    }
    if (CFGetTypeID((__bridge CFTypeRef)value) == CGColorGetTypeID()) {
        NSColor *color = [NSColor colorWithCGColor:(__bridge CGColorRef)value];
        CGFloat r = 0, g = 0, b = 0, a = 0;
        [color getRed:&r green:&g blue:&b alpha:&a];
        // Notes stores color components as 32-bit floats. Compare them at that
        // precision, or a #3366FF run written from a request never matches the
        // copy a fresh read of the saved note returns.
        return @{
            @"type": @"CGColor",
            @"red": @((double)(float)r),
            @"green": @((double)(float)g),
            @"blue": @((double)(float)b),
            @"alpha": @((double)(float)a),
        };
    }
    if ([NSStringFromClass([value class]) containsString:@"ParagraphStyle"] && [value respondsToSelector:@selector(style)]) {
        NSUInteger style = (NSUInteger)((unsigned int (*)(id, SEL))objc_msgSend)(
            value, @selector(style));
        NSMutableDictionary *out = [NSMutableDictionary dictionaryWithObject:@(style) forKey:@"style"];
        if ([value respondsToSelector:@selector(uuid)]) {
            id paraUUID = NCInstance0(value, @selector(uuid));
            if ([paraUUID isKindOfClass:[NSUUID class]]) {
                out[@"uuid"] = [(NSUUID *)paraUUID UUIDString];
            }
        }
        if ([value respondsToSelector:@selector(todo)]) {
            id todo = NCInstance0(value, @selector(todo));
            if (todo) {
                out[@"todoDone"] = @(NCInstanceBOOL0(todo, @selector(done)));
                id todoUUID = NCInstance0(todo, @selector(uuid));
                if ([todoUUID isKindOfClass:[NSUUID class]]) {
                    out[@"todoUUID"] = [(NSUUID *)todoUUID UUIDString];
                }
            }
        }
        if ([value respondsToSelector:@selector(alignment)]) {
            out[@"alignment"] = @(((NSInteger (*)(id, SEL))objc_msgSend)(value, @selector(alignment)));
        }
        if ([value respondsToSelector:@selector(indent)]) {
            out[@"indent"] = @(NCInstanceUInteger0(value, @selector(indent)));
        }
        if ([value respondsToSelector:@selector(blockQuoteLevel)]) {
            out[@"blockQuoteLevel"] = @(NCInstanceUInteger0(value, @selector(blockQuoteLevel)));
        }
        return out;
    }
    if ([NSStringFromClass([value class]) isEqualToString:@"ICTTAttachment"]) {
        NSMutableDictionary *out = [NSMutableDictionary dictionaryWithObject:@"ICTTAttachment" forKey:@"type"];
        if (NCResponds(value, @selector(attachmentIdentifier))) {
            id ident = NCInstance0(value, @selector(attachmentIdentifier));
            if ([ident isKindOfClass:[NSString class]]) {
                out[@"attachmentIdentifier"] = ident;
            }
        }
        if (NCResponds(value, @selector(attachmentUTI))) {
            id uti = NCInstance0(value, @selector(attachmentUTI));
            if ([uti isKindOfClass:[NSString class]]) {
                out[@"attachmentUTI"] = uti;
            }
        }
        return out;
    }
    return [NSString stringWithFormat:@"<%@>", NSStringFromClass([value class])];
}

// Debug: dump enumerateAttributesInRange output for a note's mergeable string.
static void handleDumpAttributes(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    if (!content.length) {
        failWithCode(@"invalid_request", @"Note has no content");
    }
    NSString *match = [cmd[@"match"] isKindOfClass:[NSString class]] ? cmd[@"match"] : nil;
    NSRange searchRange = NSMakeRange(0, content.length);
    if (match.length) {
        NSRange found = [[content string] rangeOfString:match options:NSCaseInsensitiveSearch];
        if (found.location == NSNotFound) {
            failWithCode(@"invalid_request", @"match not found");
        }
        searchRange = found;
    }
    NSMutableArray *runs = [NSMutableArray array];
    [content enumerateAttributesInRange:searchRange options:0 usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attrs, NSRange subRange, __unused BOOL *stop) {
        NSMutableDictionary *entry = [NSMutableDictionary dictionary];
        entry[@"location"] = @(subRange.location);
        entry[@"length"] = @(subRange.length);
        NSString *snippet = [[content string] substringWithRange:subRange];
        if (snippet.length > 80) {
            snippet = [[snippet substringToIndex:80] stringByAppendingString:@"…"];
        }
        entry[@"text"] = snippet ?: @"";
        NSMutableDictionary *attrMap = [NSMutableDictionary dictionary];
        [attrs enumerateKeysAndObjectsUsingBlock:^(NSAttributedStringKey key, id obj, __unused BOOL *innerStop) {
            attrMap[key] = jsonSafeAttributeValue(obj);
        }];
        entry[@"attributes"] = attrMap;
        [runs addObject:entry];
    }];
    output(@{ @"status": @"ok", @"identifier": identifier, @"runs": runs });
}

static void handleHighlightText(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    NSString *colorName = [cmd[@"color"] isKindOfClass:[NSString class]] ? cmd[@"color"] : nil;
    NSNumber *highlightCode = highlightCodeForColorName(colorName);
    if (!highlightCode) {
        failWithCode(@"invalid_request", @"color must be one of Purple, Pink, Orange, Mint, Blue");
    }
    NSString *match = [cmd[@"match"] isKindOfClass:[NSString class]] ? cmd[@"match"] : nil;

    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    if (!content.length) {
        failWithCode(@"invalid_request", @"Note has no text content");
    }

    NSRange targetRange;
    if (match.length) {
        targetRange = [[content string] rangeOfString:match options:NSCaseInsensitiveSearch];
        if (targetRange.location == NSNotFound) {
            failWithCode(@"invalid_request", @"highlight match not found");
        }
    } else {
        targetRange = NSMakeRange(0, content.length);
        match = [content string];
    }

    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        applyAttributesToMergeableString(mergeable, @{ kTTEmphasisAttribute: highlightCode }, targetRange);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(note, @"notesctl highlight");
        stampNoteDates(note, NO);
        regenerateAndSaveNote(note, context);
    } @catch (NSException *exception) {
        failException(@"Could not highlight note text", exception);
    }

    output(@{
        @"status": @"updated",
        @"identifier": objectIdentifier(note) ?: @"",
        @"highlight": colorName,
        @"match": match ?: @"",
    });
}

static NSAttributedString *bodyLinkAttributedString(NSString *displayText, NSURL *url) {
    if (!displayText.length || !url) {
        return nil;
    }
    NSMutableDictionary *attrs = [NSMutableDictionary dictionary];
    attrs[NSLinkAttributeName] = url;
    id style = newParagraphStyle(kTTStyleBody, nil);
    if (style) {
        attrs[kTTStyleAttribute] = style;
    }
    attrs[@"TTTimestamp"] = @((NSInteger)[[NSDate date] timeIntervalSince1970]);
    return [[NSAttributedString alloc] initWithString:displayText attributes:attrs];
}

static id createInlineLinkAttachment(id note, NSString *inlineId, NSString *altText, NSString *token, id context);
static NSAttributedString *inlineLinkGlyphAttributedString(NSString *inlineId);

// A whole-note link: the inline link attachment Notes makes with "Use Note
// Title as Name". Its token is the address NotesShared itself builds for a
// note (+[ICAppURLUtilities appURLForNote:]). Notes draws the chip from the
// target's current title, so `altText` is only the title at write time.
static NSAttributedString *noteLinkGlyphForTarget(
    id sourceNote,
    id targetNote,
    id context,
    NSString **tokenOut,
    NSString **titleOut
) {
    NSString *targetUUID = [objectIdentifier(targetNote) uppercaseString];
    NSString *token = [NSString stringWithFormat:
        @"applenotes://showNote?identifier=%@", targetUUID];
    id titleValue = NCResponds(targetNote, @selector(titleForLinking))
        ? NCInstance0(targetNote, @selector(titleForLinking))
        : nil;
    if (![titleValue isKindOfClass:[NSString class]] || ![(NSString *)titleValue length]) {
        @try {
            titleValue = [targetNote valueForKey:@"title"];
        } @catch (__unused NSException *exception) {
            titleValue = nil;
        }
    }
    NSString *title = [titleValue isKindOfClass:[NSString class]] ? titleValue : @"";
    NSString *inlineId = [[[NSUUID UUID] UUIDString] uppercaseString];
    id inlineAttachment = createInlineLinkAttachment(sourceNote, inlineId, title, token, context);
    if (!inlineAttachment) {
        failWithCode(@"internal_error", @"Could not create note link attachment");
    }
    NSAttributedString *glyph = inlineLinkGlyphAttributedString(inlineId);
    if (!glyph) {
        failWithCode(@"internal_error", @"Could not build note link glyph");
    }
    if (tokenOut) {
        *tokenOut = token;
    }
    if (titleOut) {
        *titleOut = title;
    }
    return glyph;
}

// The note a whole-note link points to: it must exist and be out of the
// trash. The link only reads the target, so a locked or shared target is fine.
static id resolveNoteLinkTarget(id value, NSString *field, id context) {
    NSString *targetUUID = scopeUUIDString(value, field);
    id target = resolveNote(targetUUID, context);
    if (!target) {
        // Identifiers are stored as written; older notes can be lowercase.
        target = resolveNote([targetUUID lowercaseString], context);
    }
    if (!target) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ note not found", field]
        );
    }
    id folder = NCInstance0(target, @selector(folder));
    if (objectMarkedForDeletion(target) ||
        editBoolForSelector(target, @selector(isDeletedOrInTrash)) ||
        (folder && folderIsTrash(folder))) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:@"%@ note is deleted or in the trash", field]
        );
    }
    return target;
}

static void handleAddNoteLink(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    for (NSString *key in @[@"url", @"text"]) {
        if (cmd[key] != nil) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:@"%@ is not valid with linkMode note", key]
            );
        }
    }
    id afterMatchValue = cmd[@"afterMatch"];
    if (afterMatchValue != nil && ![afterMatchValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"afterMatch must be a string");
    }
    NSString *afterMatch = afterMatchValue;
    if (![context isKindOfClass:[NSManagedObjectContext class]]) {
        failWithCode(@"context_unavailable", @"A note link requires a Core Data context");
    }
    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    id target = resolveNoteLinkTarget(cmd[@"target"], @"target", context);

    NSString *token = nil;
    NSString *title = nil;
    @try {
        NSAttributedString *glyph = noteLinkGlyphForTarget(note, target, context, &token, &title);
        if (afterMatch.length) {
            insertAttributedStringAfterMatchingParagraph(note, glyph, afterMatch);
        } else {
            insertAttributedStringAtEndOfNote(note, glyph);
        }
        bumpCloudChangeCount(note, @"notesctl note link");
        stampNoteDates(note, NO);
        regenerateAndSaveNote(note, context);
    } @catch (NSException *exception) {
        failException(@"Could not add note link", exception);
    }

    output(@{
        @"status": @"updated",
        @"identifier": objectIdentifier(note) ?: @"",
        @"linkMode": @"note",
        @"target": [objectIdentifier(target) uppercaseString] ?: @"",
        @"title": title ?: @"",
        @"token": token ?: @"",
        @"placement": afterMatch.length ? @"afterMatch" : @"end",
        @"afterMatch": afterMatch.length ? afterMatch : (id)[NSNull null],
    });
}

static void handleAddLink(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    if ([cmd[@"linkMode"] isKindOfClass:[NSString class]] &&
        [cmd[@"linkMode"] isEqualToString:@"note"]) {
        handleAddNoteLink(cmd, context);
        return;
    }
    if (cmd[@"target"] != nil) {
        failWithCode(@"invalid_request", @"target is valid only with linkMode note");
    }
    NSString *urlString = cmd[@"url"];
    if (![urlString isKindOfClass:[NSString class]] || urlString.length == 0) {
        failWithCode(@"invalid_request", @"url is required");
    }
    NSURL *url = NCValidatedExternalURL(urlString, NO);
    if (!url) {
        failWithCode(@"invalid_request", @"url is invalid");
    }
    NSString *linkMode = [cmd[@"linkMode"] isKindOfClass:[NSString class]] ? cmd[@"linkMode"] : @"raw";
    NSString *afterMatch = [cmd[@"afterMatch"] isKindOfClass:[NSString class]] ? cmd[@"afterMatch"] : nil;
    if (![linkMode isEqualToString:@"raw"] && ![linkMode isEqualToString:@"hyperlink"]) {
        failWithCode(@"invalid_request", @"linkMode must be raw, hyperlink, or note (rich uses add_url_attachment)");
    }

    NSString *displayText = urlString;
    if ([linkMode isEqualToString:@"hyperlink"]) {
        NSString *text = [cmd[@"text"] isKindOfClass:[NSString class]] ? cmd[@"text"] : nil;
        if (!text.length) {
            failWithCode(@"invalid_request", @"text is required for hyperlink mode");
        }
        displayText = text;
    }

    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);

    NSAttributedString *linkText = bodyLinkAttributedString(displayText, url);
    if (!linkText) {
        failWithCode(@"internal_error", @"Could not build link text");
    }

    @try {
        if (afterMatch.length) {
            insertAttributedStringAfterMatchingParagraph(note, linkText, afterMatch);
        } else {
            insertAttributedStringAtEndOfNote(note, linkText);
        }
        bumpCloudChangeCount(note, @"notesctl inline link");
        stampNoteDates(note, NO);
        regenerateAndSaveNote(note, context);
    } @catch (NSException *exception) {
        failException(@"Could not add inline link", exception);
    }

    output(@{
        @"status": @"updated",
        @"identifier": objectIdentifier(note) ?: @"",
        @"linkMode": linkMode,
        @"url": urlString,
        @"text": displayText,
        @"placement": afterMatch.length ? @"afterMatch" : @"end",
        @"afterMatch": afterMatch ?: [NSNull null],
    });
}

static void handleSetChecklistItem(NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    id doneValue = cmd[@"done"];
    if (!NCIsJSONBoolean(doneValue)) {
        failWithCode(@"invalid_request", @"done must be a boolean");
    }
    BOOL done = [doneValue boolValue];

    id indexValue = cmd[@"index"];
    NSString *match = [cmd[@"match"] isKindOfClass:[NSString class]] ? cmd[@"match"] : nil;
    if (indexValue == nil && !match.length) {
        failWithCode(@"invalid_request", @"index or match is required");
    }
    if (indexValue != nil && match.length) {
        failWithCode(@"invalid_request", @"Specify either index or match, not both");
    }
    NSUInteger targetIndex = 0;
    if (indexValue != nil) {
        // A Boolean or a fraction would silently name item 1 or round down.
        if (!editJSONNumberIsInteger(indexValue, 0, 100000)) {
            failWithCode(@"invalid_request", @"index must be a non-negative integer");
        }
        targetIndex = [indexValue unsignedIntegerValue];
    }

    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    if (!content.length) {
        failWithCode(@"invalid_request", @"Note has no checklist content");
    }

    NSUInteger foundIndex = 0;
    NSRange paragraphRange = checklistParagraphRangeAtIndex(content, targetIndex, match, &foundIndex);
    if (paragraphRange.location == NSNotFound) {
        failWithCode(@"invalid_request", @"Checklist item not found");
    }
    // The caller sends the text `show` gave it, so an index never ticks another
    // row, whether the list changed or the two sides count it differently.
    NSString *expectText = [cmd[@"expectText"] isKindOfClass:[NSString class]] ? cmd[@"expectText"] : nil;
    if (expectText && !checklistTextReadsAs(shownChecklistText(content, paragraphRange), expectText)) {
        failWithCode(@"conflict", @"Checklist item at this index does not have the expected text. Read the note again, or name the item with match.");
    }

    // Notes styles a whole paragraph, terminator included, with one style.
    // Change only the todo on a copy of that style: a fresh Body-based style
    // would drop the indent, alignment, quote level, and paragraph UUID, and
    // styling only the text would leave the old style on the terminator,
    // which reads as an extra empty checklist row after the item.
    NSRange enclosingRange = [content.string paragraphRangeForRange:paragraphRange];
    id existingStyle = shownParagraphStyle(content, enclosingRange);
    id existingTodo = existingStyle ? NCInstance0(existingStyle, @selector(todo)) : nil;
    id updatedTodo = copyChecklistTodoWithDone(existingTodo, done);
    id updatedStyle = nil;
    @try {
        if ([existingStyle conformsToProtocol:@protocol(NSMutableCopying)]) {
            updatedStyle = [existingStyle mutableCopy];
        }
    } @catch (__unused NSException *exception) {
        updatedStyle = nil;
    }
    if (updatedStyle && updatedTodo && NCResponds(updatedStyle, @selector(setTodo:))) {
        NCInstanceVoid1(updatedStyle, @selector(setTodo:), updatedTodo);
    } else {
        updatedStyle = newParagraphStyle(kTTStyleChecklist, updatedTodo);
    }
    if (!updatedStyle) {
        failWithCode(@"internal_error", @"Could not build checklist paragraph style");
    }
    NSNumber *persistedDone = nil;
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        applyAttributesToMergeableString(mergeable, @{ kTTStyleAttribute: updatedStyle }, enclosingRange);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        regenerateAndSaveNote(note, context);
        // Read back the todo state from the mergeable string so callers can
        // trust the reported done bit instead of the requested one.
        NSMutableAttributedString *after = mergeableAttributedStringContent(noteMergeableString(note));
        if (after && NSMaxRange(enclosingRange) <= after.length) {
            id afterStyle = shownParagraphStyle(after, enclosingRange);
            id afterTodo = afterStyle ? NCInstance0(afterStyle, @selector(todo)) : nil;
            if (afterTodo) {
                BOOL afterDone = ((BOOL (*)(id, SEL))objc_msgSend)(afterTodo, @selector(done));
                persistedDone = @(afterDone);
            }
        }
    } @catch (NSException *exception) {
        failException(@"Could not update checklist item", exception);
    }
    NSMutableDictionary *resp = [NSMutableDictionary dictionaryWithDictionary:@{
        @"status": @"updated", @"index": @(foundIndex), @"done": @(done),
    }];
    if (persistedDone) {
        resp[@"persistedDone"] = persistedDone;
    }
    output(resp);
}

static void handleRichMarkdownAction(NSString *action, NSDictionary *cmd, id context) {
    NSString *markdown = cmd[@"markdown"];
    if (![markdown isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"markdown is required");
    }
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]]
        ? cmd[@"identifier"]
        : nil;
    NSString *title = [cmd[@"title"] isKindOfClass:[NSString class]]
        ? cmd[@"title"]
        : nil;
    BOOL created = [action isEqualToString:@"set_rich_body"] && !identifier.length;
    if ([action isEqualToString:@"append_rich"] &&
        (!identifier.length || title.length)) {
        failWithCode(
            @"invalid_request",
            @"append_rich requires an exact note identifier"
        );
    }
    if ([action isEqualToString:@"set_rich_body"] &&
        ((identifier.length && title.length) || (!identifier.length && !title.length))) {
        failWithCode(
            @"invalid_request",
            @"set_rich_body requires exactly one of identifier or title"
        );
    }
    NSString *mode = [cmd[@"mode"] isKindOfClass:[NSString class]] ? cmd[@"mode"] : nil;
    if (!mode.length) {
        mode = [action isEqualToString:@"set_rich_body"] ? @"replace" : @"append";
    }
    if (![mode isEqualToString:@"append"] && ![mode isEqualToString:@"prepend"] && ![mode isEqualToString:@"replace"]) {
        failWithCode(@"invalid_request", @"mode must be append, prepend, or replace");
    }
    NSString *plainBreak = markdownPlainBreak(cmd[@"lineBreaks"]);
    if (!plainBreak) {
        failWithCode(@"invalid_request", @"lineBreaks must be space, soft, or paragraph");
    }

    if (cmd[@"dryRun"] != nil && !NCIsJSONBoolean(cmd[@"dryRun"])) {
        failWithCode(@"invalid_request", @"dryRun must be a boolean");
    }
    BOOL dryRun = [cmd[@"dryRun"] boolValue];
    NSString *ifRevision = [cmd[@"ifRevision"] isKindOfClass:[NSString class]] ? cmd[@"ifRevision"] : nil;
    if (cmd[@"ifRevision"] != nil && !ifRevision.length) {
        failWithCode(@"invalid_request", @"ifRevision must be a non-empty string");
    }
    if (created && (cmd[@"dryRun"] != nil || cmd[@"ifRevision"] != nil)) {
        failWithCode(@"invalid_request", @"Creation does not accept existing-note revision guards");
    }

    id note = created
        ? resolveOrCreateNote(cmd, context)
        : resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    if (!created) {
        // An existing note gets the same checks as every other body writer:
        // a locked or still-fetching note can present an empty document, and
        // splicing into it would replace the real body.
        requireWritableNoteBody(note);
    }
    id destinationFolder = created ? NCInstance0(note, @selector(folder)) : nil;
    NSString *expectedFolderIdentifier = objectIdentifier(destinationFolder);
    NSString *expectedAccountIdentifier = created
        ? objectIdentifier(noteAccount(note))
        : nil;
    if (created) {
        if (!expectedFolderIdentifier.length || !expectedAccountIdentifier.length) {
            failWithCode(
                @"verification_failed",
                @"Could not identify the new note's destination"
            );
        }
        // The title is already the first native paragraph. Add the imported
        // Markdown after it so creation never replaces its own title.
        mode = @"append";
    }

    NSString *revisionBefore = nil;
    NSDictionary *attachmentsBefore = nil;
    if (!created && (dryRun || ifRevision.length)) {
        revisionBefore = deleteNoteRevision(note);
        if ([mode isEqualToString:@"replace"]) {
            // Replacing the whole body would drop every native tag, mention,
            // link, and divider glyph while their records stay alive.
            NSAttributedString *existing = [mergeableAttributedStringContent(noteMergeableString(note)) copy];
            if (editRangeContainsInlineToken(existing, NSMakeRange(0, existing.length))) {
                failWithCode(
                    @"unsupported_note",
                    @"A guarded Markdown replace cannot discard native tags, mentions, note links, or dividers; remove them first"
                );
            }
        }
        if (ifRevision.length && ![ifRevision isEqualToString:revisionBefore]) {
            failWithCode(@"revision_conflict", @"Note changed since the Markdown append plan");
        }
        if (dryRun) {
            output(@{ @"status": @"planned", @"dryRun": @YES,
                      @"identifier": identifier, @"revisionBefore": revisionBefore,
                      @"folderIdentifier": objectIdentifier(NCInstance0(note, @selector(folder))) ?: @"" });
            return;
        }
        NSString *attachmentError = nil;
        attachmentsBefore = composePreservedAttachmentSnapshot(note, &attachmentError);
        if (!attachmentsBefore) {
            failWithCode(@"unsupported_note", attachmentError ?: @"Cannot verify Markdown append attachments");
        }
        if (!gScopeGuardActive) {
            gScopeGuardActive = YES;
            gScopeGuardSaveConflictCode = @"revision_conflict";
            gScopeGuardObjects = @[note];
        }
    }

    NSMutableArray<NSString *> *warnings = [NSMutableArray array];
    NSAttributedString *richContent = attributedStringFromMarkdown(markdown, plainBreak, note, warnings);
    spliceRichContentInNote(note, richContent, mode);
    if (attachmentsBefore && [richContent containsAttachmentsInRange:NSMakeRange(0, richContent.length)]) {
        // A Markdown table is a new attachment: verify the save against the set with it.
        attachmentsBefore = composePreservedAttachmentSnapshot(note, NULL);
    }
    // attributedStringFromMarkdown keeps only keys Notes stores, so the
    // spliced in-memory body is what a fresh read of the saved note shows.
    NSMutableAttributedString *expectedBody = revisionBefore.length
        ? [mergeableAttributedStringContent(noteMergeableString(note)) mutableCopy] : nil;
    regenerateAndSaveNote(note, context);

    NSString *noteID = objectIdentifier(note);
    NSMutableDictionary *response = [NSMutableDictionary dictionaryWithDictionary:@{
        @"status": created ? @"created" : @"updated",
        @"created": @(created),
    }];
    if (noteID.length) {
        response[@"identifier"] = noteID;
    }
    if (created) {
        NSDictionary *destination = verifyFreshNoteDestination(
            noteID,
            expectedFolderIdentifier,
            expectedAccountIdentifier
        );
        NSString *destinationError = [destination[@"error"]
            isKindOfClass:[NSString class]] ? destination[@"error"] : nil;
        if (destinationError.length) {
            output(@{
                @"status": @"error",
                @"code": @"verification_failed",
                @"message": destinationError,
                @"identifier": noteID ?: @"",
                @"committed": @YES,
                @"indeterminate": @YES,
            });
            exit(1);
        }
        [response addEntriesFromDictionary:destination];
    }
    if (revisionBefore.length) {
        NSDictionary *verified = composeVerifyPreservedResult(identifier, expectedBody, attachmentsBefore);
        if (verified[@"error"]) {
            output(@{ @"status": @"error", @"code": @"verification_failed",
                      @"message": verified[@"error"], @"identifier": identifier,
                      @"committed": @YES, @"indeterminate": @YES });
            exit(1);
        }
        [response addEntriesFromDictionary:verified];
        response[@"revisionBefore"] = revisionBefore;
        response[@"persisted"] = @YES;
    }
    if (warnings.count) {
        response[@"warnings"] = warnings;
    }
    output(response);
}

static NSString *smartFolderQueryJSON(id folder) {
    if (!folder) {
        return nil;
    }
    @try {
        id value = NCResponds(folder, @selector(smartFolderQueryJSON))
            ? NCInstance0(folder, @selector(smartFolderQueryJSON))
            : [folder valueForKey:@"smartFolderQueryJSON"];
        return [value isKindOfClass:[NSString class]] ? value : nil;
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static NSInteger smartFolderType(id folder) {
    if (!folder) {
        return NSIntegerMin;
    }
    @try {
        id value = [folder valueForKey:@"folderType"];
        return [value respondsToSelector:@selector(integerValue)]
            ? [value integerValue]
            : NSIntegerMin;
    } @catch (__unused NSException *exception) {
        return NSIntegerMin;
    }
}

static NSDate *smartFolderDateValue(id folder, NSString *key) {
    if (!folder || !key.length) {
        return nil;
    }
    @try {
        id value = [folder valueForKey:key];
        return [value isKindOfClass:[NSDate class]] ? value : nil;
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static NSArray *activeFoldersWithExactTitleInAccount(
    NSString *title,
    id account,
    NSString *parentIdentifier,
    id context
) {
    NSMutableArray *matches = [NSMutableArray array];
    for (id folder in fetchAll(context, @"ICFolder")) {
        NSString *actualParentIdentifier = objectIdentifier(
            scopeFolderParent(folder)
        );
        BOOL parentMatches = parentIdentifier.length
            ? [actualParentIdentifier isEqualToString:parentIdentifier]
            : !actualParentIdentifier.length;
        if (objectMarkedForDeletion(folder) ||
            !folderBelongsToAccount(folder, account) ||
            !parentMatches ||
            ![title isEqualToString:folderTitle(folder)]) {
            continue;
        }
        [matches addObject:folder];
    }
    return matches;
}

static NSDictionary *verifyPersistedSmartFolder(
    NSString *identifier,
    NSString *title,
    NSString *canonicalQueryJSON,
    NSString *accountIdentifier,
    NSString *expectedParentIdentifier,
    BOOL requireDurability
) {
    NSString *verifyPath = nil;
    NSString *verifyError = nil;
    NSManagedObjectContext *verifyContext =
        buildManagedObjectContext(&verifyPath, &verifyError);
    if (!verifyContext) {
        return @{
            @"error": verifyError ?: @"Could not create a fresh verification context",
        };
    }
    id folder = fetchByIdentifier(verifyContext, @"ICFolder", identifier);
    if (!folder || objectMarkedForDeletion(folder)) {
        return @{ @"error": @"Smart folder disappeared after save" };
    }
    id account = folderAccount(folder);
    NSString *actualAccountIdentifier = objectIdentifier(account);
    if (!actualAccountIdentifier.length ||
        ![actualAccountIdentifier isEqualToString:accountIdentifier]) {
        return @{ @"error": @"Smart folder account changed after save" };
    }
    if (![title isEqualToString:folderTitle(folder)]) {
        return @{ @"error": @"Smart folder title changed after save" };
    }
    id parent = scopeFolderParent(folder);
    NSString *parentIdentifier = objectIdentifier(parent);
    BOOL parentMatches = expectedParentIdentifier.length
        ? [parentIdentifier isEqualToString:expectedParentIdentifier]
        : !parentIdentifier.length;
    if (!parentMatches) {
        return @{ @"error": @"Smart folder destination changed after save" };
    }
    if (smartFolderType(folder) != 2) {
        return @{ @"error": @"Saved folder is not a native smart folder" };
    }
    NSString *queryError = nil;
    NSString *actualQueryJSON = canonicalSmartFolderQueryJSON(
        smartFolderQueryJSON(folder),
        &queryError
    );
    if (!actualQueryJSON.length ||
        ![actualQueryJSON isEqualToString:canonicalQueryJSON]) {
        return @{
            @"error": queryError ?: @"Smart folder query changed after save",
        };
    }
    NSDictionary *nativeValidation = validateNativeSmartFolderQuery(
        actualQueryJSON, account, verifyContext
    );
    NSString *nativeError = [nativeValidation[@"error"]
        isKindOfClass:[NSString class]] ? nativeValidation[@"error"] : nil;
    if (nativeError.length) {
        return @{ @"error": nativeError };
    }
    NSString *nativeCanonicalJSON = [nativeValidation[
        @"nativeCanonicalQueryJSON"] isKindOfClass:[NSString class]]
        ? nativeValidation[@"nativeCanonicalQueryJSON"]
        : nil;
    if (!nativeCanonicalJSON.length ||
        ![nativeCanonicalJSON isEqualToString:actualQueryJSON]) {
        return @{
            @"error": @"Smart folder query is not in NotesShared canonical form",
        };
    }
    NSArray *titleMatches = activeFoldersWithExactTitleInAccount(
        title, account, expectedParentIdentifier, verifyContext
    );
    if (titleMatches.count != 1 ||
        ![objectIdentifier(titleMatches.firstObject) isEqualToString:identifier]) {
        return @{
            @"error": @"Smart folder title is ambiguous after save",
        };
    }
    NSDate *titleDate = smartFolderDateValue(
        folder, @"dateForLastTitleModification"
    );
    NSDate *parentDate = parentIdentifier.length
        ? smartFolderDateValue(folder, @"parentModificationDate")
        : nil;
    BOOL durabilityVerified = titleDate != nil &&
        (!parentIdentifier.length || parentDate != nil);
    if (requireDurability && !durabilityVerified) {
        return @{
            @"error": @"Smart folder durability stamps did not persist",
        };
    }
    return @{
        @"identifier": identifier,
        @"title": title,
        @"queryJSON": actualQueryJSON,
        @"accountIdentifier": actualAccountIdentifier,
        @"folderType": @2,
        @"persisted": @YES,
        @"titleDurability": titleDate ? @"stamped" : @"unverified",
        @"parentIdentifier": parentIdentifier.length
            ? parentIdentifier
            : [NSNull null],
        @"parentDurability": parentIdentifier.length
            ? (parentDate ? @"stamped" : @"unverified")
            : [NSNull null],
        @"durabilityVerified": @(durabilityVerified),
        @"nativeQueryValidated": @YES,
        @"nativeMinimumSupportedVersion":
            nativeValidation[@"nativeMinimumSupportedVersion"] ?: @0,
    };
}

static void addSmartFolderQueryReceipt(
    NSMutableDictionary *response,
    NSDictionary *queryResolution
) {
    for (NSString *key in @[
        @"requestedQueryJSON",
        @"queryNormalized",
        @"outerDeletedWrapperAdded",
        @"resolvedTags",
        @"filterCount",
        @"nativeQueryValidated",
        @"nativeMinimumSupportedVersion",
    ]) {
        if (queryResolution[key] != nil) {
            response[key] = queryResolution[key];
        }
    }
}

static void outputSmartFolderVerificationFailure(
    NSString *message,
    NSString *identifier
) {
    output(@{
        @"status": @"error",
        @"code": @"verification_failed",
        @"message": message ?: @"Smart folder verification failed after save",
        @"identifier": identifier ?: @"",
        @"committed": @YES,
        @"indeterminate": @YES,
    });
    exit(1);
}

#pragma mark - Folder delete (smart and ordinary)

// `delete_smart_folder` and `delete_folder` share one plan/apply shape: exact
// `if…` guards, a dry-run revision, a tombstone, and a fresh-context proof.
// What they share lives here. Each command keeps its own checks and wording in
// its own state function and handler below.

// Sorted identifiers of the folders directly inside `folder`. A smart folder
// holds nothing, so every child counts; an ordinary folder ignores children
// that are already tombstoned. Returns nil with *errorOut set instead of
// failing, so each caller picks the error code.
static NSArray<NSString *> *folderDeleteChildIdentifiers(
    id folder,
    id context,
    BOOL smart,
    NSString **errorOut
) {
    NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
    for (id candidate in fetchAll(context, @"ICFolder")) {
        if (managedObjectsRepresentSameRecord(candidate, folder) ||
            (!smart && objectMarkedForDeletion(candidate))) {
            continue;
        }
        if (!managedObjectsRepresentSameRecord(scopeFolderParent(candidate), folder)) {
            continue;
        }
        NSString *identifier = objectIdentifier(candidate);
        if (!identifier.length) {
            if (errorOut) {
                *errorOut = @"A direct child folder has no stable identifier";
            }
            return nil;
        }
        [identifiers addObject:identifier];
    }
    [identifiers sortUsingSelector:@selector(compare:)];
    return identifiers;
}

// Sorted identifiers of the notes whose folder is `folder`, with the same
// tombstone rule and error convention as the child scan. A note the user
// deleted in Notes.app lives in Recently Deleted, so it no longer points here.
static NSArray<NSString *> *folderDeleteNoteIdentifiers(
    id folder,
    id context,
    BOOL smart,
    NSString **errorOut
) {
    NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
    for (id note in fetchAll(context, @"ICNote")) {
        id noteFolder = nil;
        @try {
            if (!NCResponds(note, @selector(folder))) {
                if (errorOut) {
                    *errorOut = @"ICNote folder relationships are unavailable";
                }
                return nil;
            }
            noteFolder = NCInstance0(note, @selector(folder));
        } @catch (NSException *exception) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Could not inspect a physical note relationship: %@",
                    exception.reason ?: exception.name];
            }
            return nil;
        }
        if (!managedObjectsRepresentSameRecord(noteFolder, folder) ||
            (!smart && objectMarkedForDeletion(note))) {
            continue;
        }
        NSString *identifier = objectIdentifier(note);
        if (!identifier.length) {
            if (errorOut) {
                *errorOut = smart
                    ? @"A physically related note has no stable identifier"
                    : @"A contained note has no stable identifier";
            }
            return nil;
        }
        [identifiers addObject:identifier];
    }
    [identifiers sortUsingSelector:@selector(compare:)];
    return identifiers;
}

// Whether `folder` still sits under the expected parent. A nil or empty
// expectation means the account root.
static BOOL folderDeleteParentMatches(id folder, NSString *expectedParentIdentifier) {
    NSString *parentIdentifier = objectIdentifier(scopeFolderParent(folder));
    return expectedParentIdentifier.length
        ? [parentIdentifier isEqualToString:expectedParentIdentifier]
        : !parentIdentifier.length;
}

// The dry-run plan for an empty folder that passed its command's checks: what
// the folder is, plus the revision an apply must send back. `queryJSON` is nil
// for an ordinary folder. Returns nil when the revision cannot be computed.
static NSDictionary *folderDeletePlan(
    id folder,
    NSString *title,
    NSString *queryJSON,
    NSString *accountIdentifier,
    NSArray<NSString *> *children,
    NSArray<NSString *> *notes
) {
    NSString *parentIdentifier = objectIdentifier(scopeFolderParent(folder));
    NSMutableDictionary *plan = [@{
        @"identifier": objectIdentifier(folder),
        @"title": title,
        @"accountIdentifier": accountIdentifier,
        @"parentIdentifier": parentIdentifier.length
            ? parentIdentifier
            : [NSNull null],
        @"folderType": queryJSON ? @2 : @0,
    } mutableCopy];
    if (queryJSON) {
        plan[@"queryJSON"] = queryJSON;
    }

    // The revision also covers what the plan does not print: the row itself,
    // its emptiness, and the two dates a rename or a move restamps.
    NSMutableDictionary *revisionState = [plan mutableCopy];
    revisionState[@"markedForDeletion"] = @NO;
    revisionState[@"childFolderIdentifiers"] = children;
    revisionState[@"physicalNoteIdentifiers"] = notes;
    if ([folder isKindOfClass:[NSManagedObject class]]) {
        NSURL *uri = [[(NSManagedObject *)folder objectID] URIRepresentation];
        if (uri.absoluteString.length) {
            revisionState[@"objectURI"] = uri.absoluteString;
        }
    }
    for (NSString *key in @[
        @"dateForLastTitleModification", @"parentModificationDate"
    ]) {
        NSDate *date = smartFolderDateValue(folder, key);
        revisionState[key] = date
            ? @([date timeIntervalSinceReferenceDate])
            : [NSNull null];
    }
    NSString *revision = editCanonicalJSONObjectDigest(revisionState);
    if (!revision.length) {
        return nil;
    }
    plan[@"childFolderCount"] = @0;
    plan[@"physicalNoteCount"] = @0;
    plan[@"revisionBefore"] = revision;
    return plan;
}

// Fresh-context proof that a folder tombstone reached the store.
// `expectedQueryJSON` is nil for an ordinary folder. Returns a dictionary with
// `error` on any mismatch; the caller reports it as a committed, indeterminate
// verification failure.
static NSDictionary *verifyDeletedFolder(
    NSString *identifier,
    NSString *expectedTitle,
    NSString *expectedQueryJSON,
    NSString *expectedAccountIdentifier,
    NSString *expectedParentIdentifier
) {
    BOOL smart = expectedQueryJSON != nil;
    @try {
        NSString *verifyPath = nil;
        NSString *verifyError = nil;
        NSManagedObjectContext *verifyContext =
            buildManagedObjectContext(&verifyPath, &verifyError);
        if (!verifyContext) {
            return @{
                @"error": verifyError ?: @"Could not create a fresh verification context",
            };
        }
        id folder = fetchByIdentifier(verifyContext, @"ICFolder", identifier);
        if (!folder || !objectMarkedForDeletion(folder)) {
            return @{
                @"error": smart
                    ? @"Smart-folder tombstone did not persist"
                    : @"Folder tombstone did not persist",
            };
        }
        if (smartFolderType(folder) != (smart ? 2 : 0) ||
            ![folderTitle(folder) isEqualToString:expectedTitle]) {
            return @{
                @"error": smart
                    ? @"Tombstoned smart-folder identity changed"
                    : @"Tombstoned folder identity changed",
            };
        }
        if (smart) {
            NSString *queryJSON = canonicalSmartFolderQueryJSON(
                smartFolderQueryJSON(folder), nil
            );
            if (![queryJSON isEqualToString:expectedQueryJSON]) {
                return @{ @"error": @"Tombstoned smart-folder query changed" };
            }
        }
        NSString *accountIdentifier = objectIdentifier(folderAccount(folder));
        if (![accountIdentifier isEqualToString:expectedAccountIdentifier] ||
            !folderDeleteParentMatches(folder, expectedParentIdentifier)) {
            return @{
                @"error": smart
                    ? @"Tombstoned smart-folder destination changed"
                    : @"Tombstoned folder destination changed",
            };
        }
        NSString *relationshipError = nil;
        NSArray<NSString *> *children = folderDeleteChildIdentifiers(
            folder, verifyContext, smart, &relationshipError
        );
        if (!children) {
            return @{
                @"error": relationshipError ?:
                    @"Could not inspect direct child folders after save",
            };
        }
        NSArray<NSString *> *notes = folderDeleteNoteIdentifiers(
            folder, verifyContext, smart, &relationshipError
        );
        if (!notes) {
            return @{
                @"error": relationshipError ?: (smart
                    ? @"Could not inspect physical note relationships after save"
                    : @"Could not inspect contained notes after save"),
            };
        }
        if (children.count || notes.count) {
            return @{
                @"error": smart
                    ? @"Tombstoned smart folder gained a physical relationship"
                    : @"Tombstoned folder gained content after save",
            };
        }
        NSMutableDictionary *verified = [@{
            @"identifier": identifier,
            @"title": expectedTitle,
            @"accountIdentifier": expectedAccountIdentifier,
            @"parentIdentifier": expectedParentIdentifier.length
                ? expectedParentIdentifier
                : [NSNull null],
            @"folderType": smart ? @2 : @0,
            @"persisted": @YES,
            @"tombstoneVerified": @YES,
        } mutableCopy];
        if (smart) {
            verified[@"queryJSON"] = expectedQueryJSON;
        }
        return verified;
    } @catch (NSException *exception) {
        NSString *reason = exception.reason ?: exception.name;
        return @{
            @"error": smart
                ? [NSString stringWithFormat:
                    @"Smart-folder post-save verification threw: %@", reason]
                : [NSString stringWithFormat:
                    @"Folder post-save verification threw: %@", reason],
        };
    }
}

// A required, non-empty string guard such as `ifTitle`.
static NSString *folderDeleteRequiredGuard(NSDictionary *cmd, NSString *key) {
    NSString *value = cmd[key];
    if (![value isKindOfClass:[NSString class]] || !value.length) {
        failWithCode(
            @"invalid_request",
            [key stringByAppendingString:@" is required"]
        );
    }
    return value;
}

// `ifParentIdentifier` must be present: a stable identifier, or null for a
// folder at the account root (returned as nil). `kind` names the folder in the
// message, as in "smart folder".
static NSString *folderDeleteParentGuard(NSDictionary *cmd, NSString *kind) {
    if (![cmd.allKeys containsObject:@"ifParentIdentifier"]) {
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:
                @"ifParentIdentifier is required and must be null for an account-root %@",
                kind]
        );
    }
    id parentValue = cmd[@"ifParentIdentifier"];
    if (parentValue == [NSNull null]) {
        return nil;
    }
    if (![parentValue isKindOfClass:[NSString class]] ||
        ![(NSString *)parentValue length]) {
        failWithCode(
            @"invalid_request",
            @"ifParentIdentifier must be a stable identifier or null"
        );
    }
    return scopeFolderIdentifierString(parentValue, @"ifParentIdentifier");
}

// Read the plan/apply switch: an explicit `dryRun`, and `ifRevision` on an
// apply only. Sets *dryRunOut and returns the revision (nil on a dry-run).
static NSString *folderDeleteRevisionGuard(
    NSDictionary *cmd,
    NSString *action,
    BOOL *dryRunOut
) {
    id dryRunValue = cmd[@"dryRun"];
    if (!NCIsJSONBoolean(dryRunValue)) {
        failWithCode(
            @"invalid_request",
            [action stringByAppendingString:
                @" requires explicit dryRun true or false"]
        );
    }
    BOOL dryRun = [dryRunValue boolValue];
    id revisionValue = cmd[@"ifRevision"];
    NSString *ifRevision = [revisionValue isKindOfClass:[NSString class]]
        ? revisionValue
        : nil;
    if (dryRun && revisionValue != nil) {
        failWithCode(
            @"invalid_request",
            @"ifRevision is apply-only; remove it from the dry-run"
        );
    }
    if (!dryRun && !ifRevision.length) {
        failWithCode(
            @"invalid_request",
            [action stringByAppendingString:
                @" apply requires ifRevision from a matching dry-run"]
        );
    }
    *dryRunOut = dryRun;
    return ifRevision;
}

// The dry-run response: the plan, marked as not committed.
static NSMutableDictionary *folderDeleteDryRunResponse(NSDictionary *plan) {
    NSMutableDictionary *response = [plan mutableCopy];
    response[@"status"] = @"planned";
    response[@"dryRun"] = @YES;
    response[@"committed"] = @NO;
    response[@"wouldDelete"] = @YES;
    return response;
}

// Tombstone `folder` and save. The folder joins the optimistic-locking save
// set, so a change made to it since the plan fails the save as
// revision_conflict. `failurePrefix` leads the message when NotesShared throws.
static void folderDeleteTombstoneAndSave(
    id folder,
    id context,
    NSString *changeReason,
    NSString *failurePrefix
) {
    if ([context isKindOfClass:[NSManagedObjectContext class]]) {
        gScopeGuardActive = YES;
        gScopeGuardSaveConflictCode = @"revision_conflict";
        gScopeGuardObjects = @[folder];
    }
    @try {
        NCInstanceVoid0(folder, @selector(markForDeletion));
        if (!objectMarkedForDeletion(folder)) {
            if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                [(NSManagedObjectContext *)context rollback];
            }
            failWithCode(
                @"delete_failed",
                @"ICFolder did not enter the tombstoned state"
            );
        }
        bumpCloudChangeCount(folder, changeReason);
        saveContext(context);
    } @catch (NSException *exception) {
        failException(failurePrefix, exception);
    }
}

// Read the saved tombstone back and build the success receipt from it. A
// failed proof is reported as committed and indeterminate, and exits.
static NSMutableDictionary *folderDeleteVerifiedReceipt(
    NSString *identifier,
    NSString *revisionBefore,
    NSString *expectedTitle,
    NSString *expectedQueryJSON,
    NSString *expectedAccountIdentifier,
    NSString *expectedParentIdentifier
) {
    NSDictionary *verified = verifyDeletedFolder(
        identifier,
        expectedTitle,
        expectedQueryJSON,
        expectedAccountIdentifier,
        expectedParentIdentifier
    );
    NSString *verificationError = [verified[@"error"]
        isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
    if (verificationError.length) {
        outputSmartFolderVerificationFailure(verificationError, identifier);
    }
    NSMutableDictionary *response = [verified mutableCopy];
    response[@"status"] = @"deleted";
    response[@"changed"] = @YES;
    response[@"dryRun"] = @NO;
    response[@"committed"] = @YES;
    response[@"revisionBefore"] = revisionBefore;
    response[@"childFolderCount"] = @0;
    response[@"physicalNoteCount"] = @0;
    return response;
}

#pragma mark - Smart folder delete

// Check every exact guard against the live smart folder and return its
// dry-run plan. A folder that is not a smart folder is unsupported_folder, a
// drifted guard is revision_conflict, and any child or note is unsafe_folder.
static NSDictionary *smartFolderDeleteState(
    id folder,
    NSString *expectedTitle,
    NSString *expectedQueryJSON,
    NSString *expectedAccountIdentifier,
    NSString *expectedParentIdentifier,
    id context
) {
    scopeRefreshObject(folder, @"Smart-folder delete target", @"revision_conflict");
    scopeRequireActiveFolder(
        folder, @"Smart-folder delete target", @"revision_conflict"
    );
    if (!objectIdentifier(folder).length) {
        failWithCode(
            @"unsupported_folder",
            @"Smart-folder delete target has no stable identifier"
        );
    }
    if (smartFolderType(folder) != 2) {
        failWithCode(
            @"unsupported_folder",
            @"Refusing to delete a folder that is not a native smart folder"
        );
    }
    NSString *title = folderTitle(folder);
    if (![title isEqualToString:expectedTitle]) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder title changed after the exact guard was captured"
        );
    }
    NSString *queryError = nil;
    NSString *queryJSON = canonicalSmartFolderQueryJSON(
        smartFolderQueryJSON(folder), &queryError
    );
    if (!queryJSON.length) {
        failWithCode(
            @"unsupported_folder",
            queryError ?: @"Smart-folder query is unreadable"
        );
    }
    if (![queryJSON isEqualToString:expectedQueryJSON]) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder query changed after the exact guard was captured"
        );
    }
    NSString *accountIdentifier = objectIdentifier(folderAccount(folder));
    if (!accountIdentifier.length ||
        ![accountIdentifier isEqualToString:expectedAccountIdentifier]) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder account changed after the exact guard was captured"
        );
    }
    if (!folderDeleteParentMatches(folder, expectedParentIdentifier)) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder parent changed after the exact guard was captured"
        );
    }
    NSString *relationshipError = nil;
    NSArray<NSString *> *children = folderDeleteChildIdentifiers(
        folder, context, YES, &relationshipError
    );
    if (!children) {
        failWithCode(
            @"unsupported_folder",
            relationshipError ?: @"Could not inspect direct child folders"
        );
    }
    if (children.count) {
        failWithCode(
            @"unsafe_folder",
            @"Refusing to delete a smart folder that has direct child folders"
        );
    }
    NSArray<NSString *> *notes = folderDeleteNoteIdentifiers(
        folder, context, YES, &relationshipError
    );
    if (!notes) {
        failWithCode(
            @"unsupported_folder",
            relationshipError ?: @"Could not inspect physical note relationships"
        );
    }
    if (notes.count) {
        failWithCode(
            @"unsafe_folder",
            @"Refusing to delete a smart folder with physical note relationships"
        );
    }
    if (!NCResponds(folder, @selector(markForDeletion))) {
        failWithCode(
            @"not_implemented",
            @"ICFolder smart-folder tombstone APIs are unavailable"
        );
    }
    NSDictionary *plan = folderDeletePlan(
        folder, title, queryJSON, accountIdentifier, children, notes
    );
    if (!plan) {
        failWithCode(
            @"internal_error",
            @"Could not compute the native smart-folder delete revision"
        );
    }
    return plan;
}

// `delete_smart_folder`: guarded plan/apply deletion of one smart folder.
static void handleDeleteSmartFolder(NSDictionary *cmd, id context) {
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"identifier", @"ifTitle", @"ifCurrentQueryJSON",
            @"ifAccountIdentifier", @"ifParentIdentifier", @"dryRun",
            @"ifRevision",
        ]],
        @"delete_smart_folder request"
    );
    NSString *identifier = scopeFolderIdentifierString(
        cmd[@"identifier"], @"identifier"
    );
    NSString *expectedTitle = folderDeleteRequiredGuard(cmd, @"ifTitle");
    NSString *queryError = nil;
    NSString *expectedQueryJSON = canonicalSmartFolderQueryJSON(
        cmd[@"ifCurrentQueryJSON"], &queryError
    );
    if (!expectedQueryJSON.length) {
        failWithCode(
            @"invalid_request",
            cmd[@"ifCurrentQueryJSON"] ? queryError : @"ifCurrentQueryJSON is required"
        );
    }
    NSString *expectedAccountIdentifier =
        folderDeleteRequiredGuard(cmd, @"ifAccountIdentifier");
    NSString *expectedParentIdentifier =
        folderDeleteParentGuard(cmd, @"smart folder");
    BOOL dryRun = NO;
    NSString *ifRevision =
        folderDeleteRevisionGuard(cmd, @"delete_smart_folder", &dryRun);
    id folder = fetchByIdentifier(context, @"ICFolder", identifier);
    if (!folder) {
        failWithCode(
            dryRun ? @"invalid_request" : @"revision_conflict",
            @"Smart-folder delete target no longer exists"
        );
    }
    NSDictionary *state = smartFolderDeleteState(
        folder,
        expectedTitle,
        expectedQueryJSON,
        expectedAccountIdentifier,
        expectedParentIdentifier,
        context
    );
    if (dryRun) {
        output(folderDeleteDryRunResponse(state));
        return;
    }
    if (![ifRevision isEqualToString:state[@"revisionBefore"]]) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder revision changed after the dry-run"
        );
    }
    folderDeleteTombstoneAndSave(
        folder,
        context,
        @"notesctl delete_smart_folder",
        @"Could not delete smart folder"
    );
    @try {
        if (privateTestFailureEnabled(
                @"NOTESCTL_PRIVATE_TEST_SMART_FOLDER_DELETE_THROW_AFTER_SAVE")) {
            [NSException raise:
                @"NotesctlInjectedSmartFolderDeletePostSaveFailure"
                        format:@"Injected exception after smart-folder delete save"];
        }
        if (privateTestFailureEnabled(
                @"NOTESCTL_PRIVATE_TEST_SMART_FOLDER_DELETE_VERIFY_FAILURE")) {
            outputSmartFolderVerificationFailure(
                @"Forced smart-folder delete verification failure after save",
                identifier
            );
        }
        output(folderDeleteVerifiedReceipt(
            identifier,
            ifRevision,
            expectedTitle,
            expectedQueryJSON,
            expectedAccountIdentifier,
            expectedParentIdentifier
        ));
    } @catch (NSException *exception) {
        outputSmartFolderVerificationFailure(
            [NSString stringWithFormat:
                @"Smart-folder post-save verification threw: %@",
                exception.reason ?: exception.name],
            identifier
        );
    }
}

#pragma mark - Physical folder delete

// Why `delete_folder` must refuse this ICFolder, or nil when it is an ordinary
// user-created physical folder. Every reason is a hard `invalid_request`; there
// is no override. Smart folders have their own guarded command, and the trash,
// the account's default "Notes" folder, other system folders, and shared or
// collaborated folders are never deletable through NotesCTL.
static NSString *physicalFolderDeleteRefusal(id folder, NSString *identifier) {
    if (folderIsTrash(folder)) {
        return @"Refusing to delete the Recently Deleted folder";
    }
    if (smartFolderType(folder) == 2 ||
        smartFolderQueryJSON(folder).length ||
        editBoolForSelector(folder, @selector(isSmartFolder))) {
        return @"Refusing to delete a smart folder; use smart-folder delete";
    }
    NSInteger folderType = smartFolderType(folder);
    if (folderType != 0) {
        return [NSString stringWithFormat:
            @"Refusing to delete a folder with unsupported folderType %ld",
            (long)folderType];
    }
    if ([identifier hasPrefix:@"DefaultFolder-"] ||
        editBoolForSelector(folder, @selector(isSystemFolder))) {
        return @"Refusing to delete a system or default folder";
    }
    id account = folderAccount(folder);
    @try {
        if (account && NCResponds(account, @selector(defaultFolder)) &&
            managedObjectsRepresentSameRecord(
                NCInstance0(account, @selector(defaultFolder)), folder)) {
            return @"Refusing to delete the account's default Notes folder";
        }
        if (account && NCResponds(account, @selector(defaultFolderIdentifier))) {
            id defaultIdentifier = NCInstance0(
                account, @selector(defaultFolderIdentifier)
            );
            if ([defaultIdentifier isKindOfClass:[NSString class]] &&
                [defaultIdentifier isEqualToString:identifier]) {
                return @"Refusing to delete the account's default Notes folder";
            }
        }
    } @catch (__unused NSException *exception) {
        return @"Could not inspect the account's default folder";
    }
    if (editBoolForSelector(folder, @selector(isSharedViaICloud))) {
        return @"Refusing to delete a shared or collaborated folder";
    }
    if (NCResponds(folder, @selector(isDeletable)) &&
        !editBoolForSelector(folder, @selector(isDeletable))) {
        return @"NotesShared reports this folder is not deletable";
    }
    return nil;
}

// Check every exact guard against the live ordinary folder and return its
// dry-run plan. A protected folder is invalid_request, a drifted guard is
// revision_conflict, and a folder that still holds something is unsafe_folder.
static NSDictionary *physicalFolderDeleteState(
    id folder,
    NSString *expectedTitle,
    NSString *expectedAccountIdentifier,
    NSString *expectedParentIdentifier,
    id context
) {
    scopeRefreshObject(folder, @"Folder delete target", @"revision_conflict");
    NSString *identifier = objectIdentifier(folder);
    if (!identifier.length) {
        failWithCode(
            @"unsupported_folder",
            @"Folder delete target has no stable identifier"
        );
    }
    NSString *refusal = physicalFolderDeleteRefusal(folder, identifier);
    if (refusal.length) {
        failWithCode(@"invalid_request", refusal);
    }
    scopeRequireActiveFolder(folder, @"Folder delete target", @"revision_conflict");
    NSString *title = folderTitle(folder);
    if (![title isEqualToString:expectedTitle]) {
        failWithCode(
            @"revision_conflict",
            @"Folder title changed after the exact guard was captured"
        );
    }
    NSString *accountIdentifier = objectIdentifier(folderAccount(folder));
    if (!accountIdentifier.length ||
        ![accountIdentifier isEqualToString:expectedAccountIdentifier]) {
        failWithCode(
            @"revision_conflict",
            @"Folder account changed after the exact guard was captured"
        );
    }
    if (!folderDeleteParentMatches(folder, expectedParentIdentifier)) {
        failWithCode(
            @"revision_conflict",
            @"Folder parent changed after the exact guard was captured"
        );
    }
    NSString *relationshipError = nil;
    NSArray<NSString *> *children = folderDeleteChildIdentifiers(
        folder, context, NO, &relationshipError
    );
    if (!children) {
        failWithCode(
            @"unsupported_folder",
            relationshipError ?: @"Could not inspect direct child folders"
        );
    }
    NSArray<NSString *> *notes = folderDeleteNoteIdentifiers(
        folder, context, NO, &relationshipError
    );
    if (!notes) {
        failWithCode(
            @"unsupported_folder",
            relationshipError ?: @"Could not inspect contained notes"
        );
    }
    if (children.count) {
        failWithCode(
            @"unsafe_folder",
            [NSString stringWithFormat:
                @"Refusing to delete a folder with %lu child folder(s); move or delete them first",
                (unsigned long)children.count]
        );
    }
    if (notes.count) {
        failWithCode(
            @"unsafe_folder",
            [NSString stringWithFormat:
                @"Refusing to delete a folder with %lu note(s); move or delete them first",
                (unsigned long)notes.count]
        );
    }
    if (!NCResponds(folder, @selector(markForDeletion))) {
        failWithCode(
            @"not_implemented",
            @"ICFolder tombstone APIs are unavailable"
        );
    }
    NSDictionary *plan = folderDeletePlan(
        folder, title, nil, accountIdentifier, children, notes
    );
    if (!plan) {
        failWithCode(
            @"internal_error",
            @"Could not compute the native folder delete revision"
        );
    }
    return plan;
}

// `delete_folder`: guarded plan/apply deletion of one empty ordinary folder.
// Deleting through Notes.app automation only touched the app's in-memory model,
// so a helper-created folder came back after a relaunch. Tombstoning the record
// in the store (`markForDeletion` plus a cloud change count bump) is what the
// sync engine actually honors, and the fresh-context read-back proves it.
static void handleDeleteFolder(NSDictionary *cmd, id context) {
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"identifier", @"ifTitle", @"ifAccountIdentifier",
            @"ifParentIdentifier", @"dryRun", @"ifRevision",
        ]],
        @"delete_folder request"
    );
    NSString *identifier = scopeFolderIdentifierString(
        cmd[@"identifier"], @"identifier"
    );
    NSString *expectedTitle = folderDeleteRequiredGuard(cmd, @"ifTitle");
    NSString *expectedAccountIdentifier =
        folderDeleteRequiredGuard(cmd, @"ifAccountIdentifier");
    NSString *expectedParentIdentifier = folderDeleteParentGuard(cmd, @"folder");
    BOOL dryRun = NO;
    NSString *ifRevision =
        folderDeleteRevisionGuard(cmd, @"delete_folder", &dryRun);
    id folder = fetchByIdentifier(context, @"ICFolder", identifier);
    if (!folder) {
        failWithCode(
            dryRun ? @"invalid_request" : @"revision_conflict",
            @"Folder delete target no longer exists"
        );
    }
    NSDictionary *state = physicalFolderDeleteState(
        folder,
        expectedTitle,
        expectedAccountIdentifier,
        expectedParentIdentifier,
        context
    );
    if (dryRun) {
        NSMutableDictionary *response = folderDeleteDryRunResponse(state);
        response[@"notesAppRunning"] = @(cloudSyncHostIsRunning());
        output(response);
        return;
    }
    if (![ifRevision isEqualToString:state[@"revisionBefore"]]) {
        failWithCode(
            @"revision_conflict",
            @"Folder revision changed after the dry-run"
        );
    }
    folderDeleteTombstoneAndSave(
        folder, context, @"notesctl delete_folder", @"Could not delete folder"
    );
    @try {
        if (privateTestFailureEnabled(
                @"NOTESCTL_PRIVATE_TEST_FOLDER_DELETE_THROW_AFTER_SAVE")) {
            [NSException raise:@"NotesctlInjectedFolderDeletePostSaveFailure"
                        format:@"Injected exception after folder delete save"];
        }
        if (privateTestFailureEnabled(
                @"NOTESCTL_PRIVATE_TEST_FOLDER_DELETE_VERIFY_FAILURE")) {
            outputSmartFolderVerificationFailure(
                @"Forced folder delete verification failure after save",
                identifier
            );
        }
        NSMutableDictionary *response = folderDeleteVerifiedReceipt(
            identifier,
            ifRevision,
            expectedTitle,
            nil,
            expectedAccountIdentifier,
            expectedParentIdentifier
        );
        // Same visibility class as create_folder: a running Notes.app may keep
        // the folder in its sidebar until it relaunches, even though the store
        // row is now tombstoned. Say so rather than reporting a bare success.
        BOOL notesAppRunning = cloudSyncHostIsRunning();
        NSArray<NSString *> *warnings = notesAppRunning
            ? @[@"Folder tombstoned in the Notes store, but a running Notes.app may keep showing it until it relaunches. Run `notesctl sync-push` (quits and relaunches Notes.app, only with permission) or quit and reopen Notes.app to make the deletion visible."]
            : @[];
        response[@"notesAppRunning"] = @(notesAppRunning);
        response[@"warnings"] = warnings;
        output(response);
    } @catch (NSException *exception) {
        outputSmartFolderVerificationFailure(
            [NSString stringWithFormat:
                @"Folder post-save verification threw: %@",
                exception.reason ?: exception.name],
            identifier
        );
    }
}

static void handleCreateSmartFolder(NSDictionary *cmd, id context) {
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"title", @"queryJSON", @"account", @"parent",
            @"repairExisting", @"ifCurrentQueryJSON", @"scopeGuard",
        ]],
        @"create_smart_folder request"
    );
    NSString *title = cmd[@"title"];
    if (![title isKindOfClass:[NSString class]] || title.length == 0) {
        failWithCode(@"invalid_request", @"title is required");
    }
    if (cmd[@"parent"] != nil &&
        ![cmd[@"parent"] isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"parent must be a string");
    }
    if (cmd[@"account"] != nil &&
        ![cmd[@"account"] isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"account must be a string");
    }
    NSString *parentRef = cmd[@"parent"];
    NSString *accountRef = cmd[@"account"];
    if (parentRef.length && accountRef.length) {
        failWithCode(@"invalid_request", @"Specify either account or parent, not both");
    }
    id repairValue = cmd[@"repairExisting"];
    if (repairValue != nil && !NCIsJSONBoolean(repairValue)) {
        failWithCode(@"invalid_request", @"repairExisting must be true or false");
    }
    BOOL repairExisting = [repairValue boolValue];
    id expectedQueryValue = cmd[@"ifCurrentQueryJSON"];
    NSString *expectedQueryJSON = nil;
    if (expectedQueryValue != nil) {
        NSString *expectedError = nil;
        expectedQueryJSON = canonicalSmartFolderQueryJSON(
            expectedQueryValue, &expectedError
        );
        if (!expectedQueryJSON.length) {
            failWithCode(
                @"invalid_request",
                expectedError ?: @"ifCurrentQueryJSON is invalid"
            );
        }
    }
    if (repairExisting != (expectedQueryJSON.length > 0)) {
        failWithCode(
            @"invalid_request",
            @"repairExisting and ifCurrentQueryJSON must be provided together"
        );
    }

    NSString *capabilityReason = smartFolderCapabilityReason(context);
    if (capabilityReason.length) {
        failWithCode(@"not_implemented", capabilityReason);
    }

    Class folderClass = NCClass(@"ICFolder");
    id parent = nil;
    id account = nil;
    if (parentRef.length) {
        parent = resolvePhysicalDestinationFolder(parentRef, nil, context);
        if (!parent) {
            failWithCode(@"invalid_request", @"Parent folder not found");
        }
        account = folderAccount(parent);
    } else {
        account = resolveAccount(accountRef, context);
    }
    if (!account) {
        failWithCode(@"invalid_request", @"Account not found");
    }
    NSString *accountIdentifier = objectIdentifier(account);
    if (!accountIdentifier.length) {
        failWithCode(@"internal_error", @"Destination account has no stable identifier");
    }
    NSDictionary *queryResolution = requireResolvedSmartFolderQuery(
        cmd, account, context
    );
    NSString *queryJSON = queryResolution[@"queryJSON"];

    NSString *expectedParentIdentifier = objectIdentifier(parent);
    NSArray *matches = activeFoldersWithExactTitleInAccount(
        title, account, expectedParentIdentifier, context
    );
    if (matches.count > 1) {
        failWithCode(
            @"conflict",
            @"Multiple active folders have this exact title in the destination account"
        );
    }
    if (matches.count == 1) {
        id existing = matches.firstObject;
        NSString *existingQuery = canonicalSmartFolderQueryJSON(
            smartFolderQueryJSON(existing),
            nil
        );
        if (smartFolderType(existing) != 2 || !existingQuery.length) {
            failWithCode(
                @"conflict",
                @"An active folder with this title is not a valid smart folder"
            );
        }
        if (repairExisting &&
            ![existingQuery isEqualToString:expectedQueryJSON]) {
            failWithCode(
                @"revision_conflict",
                @"Smart-folder query changed before guarded repair"
            );
        }
        if (![existingQuery isEqualToString:queryJSON]) {
            if (!repairExisting) {
                failWithCode(
                    @"conflict",
                    @"An active smart folder with this title has a different query; use guarded repair"
                );
            }
            BOOL parentStamped = expectedParentIdentifier.length
                ? smartFolderDateValue(existing, @"parentModificationDate") != nil
                : YES;
            BOOL titleStamped =
                smartFolderDateValue(existing, @"dateForLastTitleModification") != nil;
            @try {
                NCInstanceVoid1(
                    existing,
                    @selector(setSmartFolderQueryJSON:),
                    queryJSON
                );
                if (!titleStamped) {
                    titleStamped = stampFolderTitleModification(existing);
                }
                if (expectedParentIdentifier.length && !parentStamped) {
                    parentStamped = stampFolderParentReference(existing);
                }
                if (!titleStamped || !parentStamped) {
                    if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                        [(NSManagedObjectContext *)context rollback];
                    }
                    failWithCode(
                        @"not_implemented",
                        @"ICFolder smart-folder durability fields are unavailable"
                    );
                }
                bumpCloudChangeCount(existing, @"notesctl repair_smart_folder");
                id previousPolicy = nil;
                if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                    previousPolicy = [(NSManagedObjectContext *)context mergePolicy];
                    [(NSManagedObjectContext *)context
                        setMergePolicy:NSErrorMergePolicy];
                }
                saveContext(context);
                if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                    [(NSManagedObjectContext *)context setMergePolicy:previousPolicy];
                }
            } @catch (NSException *exception) {
                failException(@"Could not repair smart folder", exception);
            }
            NSString *existingIdentifier = objectIdentifier(existing);
            if (privateTestFailureEnabled(
                    @"NOTESCTL_PRIVATE_TEST_SMART_FOLDER_VERIFY_FAILURE")) {
                outputSmartFolderVerificationFailure(
                    @"Forced smart-folder verification failure after save",
                    existingIdentifier
                );
            }
            NSDictionary *verified = verifyPersistedSmartFolder(
                existingIdentifier,
                title,
                queryJSON,
                accountIdentifier,
                expectedParentIdentifier,
                YES
            );
            NSString *verificationError = [verified[@"error"]
                isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
            if (verificationError.length) {
                outputSmartFolderVerificationFailure(
                    verificationError, existingIdentifier
                );
            }
            NSMutableDictionary *response = [verified mutableCopy];
            [response removeObjectForKey:@"parentIdentifier"];
            [response removeObjectForKey:@"parentDurability"];
            if (expectedParentIdentifier.length) {
                response[@"parentIdentifier"] = expectedParentIdentifier;
                response[@"parentDurability"] = verified[@"parentDurability"];
            }
            response[@"status"] = @"updated";
            response[@"changed"] = @YES;
            response[@"existing"] = @YES;
            response[@"repaired"] = @YES;
            response[@"previousQueryJSON"] = existingQuery;
            addSmartFolderQueryReceipt(response, queryResolution);
            output(response);
            return;
        }
        NSString *existingIdentifier = objectIdentifier(existing);
        NSDictionary *verified = verifyPersistedSmartFolder(
            existingIdentifier,
            title,
            queryJSON,
            accountIdentifier,
            expectedParentIdentifier,
            NO
        );
        NSString *verificationError = [verified[@"error"]
            isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
        if (verificationError.length) {
            failWithCode(@"verification_failed", verificationError);
        }
        NSMutableDictionary *response = [verified mutableCopy];
        [response removeObjectForKey:@"parentIdentifier"];
        [response removeObjectForKey:@"parentDurability"];
        NSString *existingParentIdentifier = [verified[@"parentIdentifier"]
            isKindOfClass:[NSString class]]
            ? verified[@"parentIdentifier"]
            : nil;
        if (existingParentIdentifier.length) {
            response[@"parentIdentifier"] = existingParentIdentifier;
            response[@"parentDurability"] = verified[@"parentDurability"];
        }
        response[@"status"] = @"ok";
        response[@"changed"] = @NO;
        response[@"existing"] = @YES;
        response[@"repaired"] = @NO;
        addSmartFolderQueryReceipt(response, queryResolution);
        output(response);
        return;
    }
    if (repairExisting) {
        failWithCode(
            @"revision_conflict",
            @"Smart-folder target no longer exists for guarded repair"
        );
    }

    id folder = nil;
    BOOL parentStamped = NO;
    BOOL titleStamped = NO;
    @try {
        if (parent) {
            folder = NCCall1(folderClass, @selector(newFolderInParentFolder:), parent);
        } else {
            folder = NCCall1(folderClass, @selector(newFolderInAccount:), account);
        }
        if (!folder) {
            failWithCode(@"internal_error", @"ICFolder factory returned nil");
        }
        if (NCResponds(folder, @selector(setTitle:))) {
            NCInstanceVoid1(folder, @selector(setTitle:), title);
        }
        if (!NCResponds(folder, @selector(setSmartFolderQueryJSON:))) {
            failWithCode(@"internal_error", @"ICFolder does not support setSmartFolderQueryJSON:");
        }
        NCInstanceVoid1(folder, @selector(setSmartFolderQueryJSON:), queryJSON);
        if (NCResponds(folder, @selector(setFolderType:))) {
            NCInstanceVoidShort(folder, @selector(setFolderType:), (short)2);
        }
        // Same three durability requirements as handleCreateFolder: the
        // ICFolder factories leave the change count at zero, -setTitle: never
        // stamps dateForLastTitleModification, and a nested smart folder needs
        // its parentModificationDate stamped or the first server echo drops
        // the parent. A smart folder is an ordinary synced ICFolder row.
        if (parent) {
            parentStamped = stampFolderParentReference(folder);
        }
        titleStamped = stampFolderTitleModification(folder);
        if (!titleStamped || (parent && !parentStamped)) {
            if ([context isKindOfClass:[NSManagedObjectContext class]]) {
                [(NSManagedObjectContext *)context rollback];
            }
            failWithCode(
                @"not_implemented",
                @"ICFolder smart-folder durability fields are unavailable"
            );
        }
        bumpCloudChangeCount(folder, @"notesctl create_smart_folder");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not create smart folder", exception);
    }
    NSString *folderIdentifier = objectIdentifier(folder);
    if (privateTestFailureEnabled(
            @"NOTESCTL_PRIVATE_TEST_SMART_FOLDER_VERIFY_FAILURE")) {
        outputSmartFolderVerificationFailure(
            @"Forced smart-folder verification failure after save",
            folderIdentifier
        );
    }
    NSDictionary *verified = verifyPersistedSmartFolder(
        folderIdentifier,
        title,
        queryJSON,
        accountIdentifier,
        expectedParentIdentifier,
        YES
    );
    NSString *verificationError = [verified[@"error"]
        isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
    if (verificationError.length) {
        outputSmartFolderVerificationFailure(
            verificationError,
            folderIdentifier
        );
    }
    NSMutableDictionary *response = [verified mutableCopy];
    [response removeObjectForKey:@"parentIdentifier"];
    [response removeObjectForKey:@"parentDurability"];
    if (parent) {
        response[@"parentIdentifier"] = objectIdentifier(parent) ?: @"";
        response[@"parentDurability"] = @"stamped";
    }
    response[@"status"] = @"created";
    response[@"changed"] = @YES;
    response[@"existing"] = @NO;
    response[@"repaired"] = @NO;
    addSmartFolderQueryReceipt(response, queryResolution);
    output(response);
}

static void handleGetTranscript(NSDictionary *cmd, id context) {
    NSString *noteIdentifier = [cmd[@"noteIdentifier"] isKindOfClass:[NSString class]] ? cmd[@"noteIdentifier"] : nil;
    NSString *attachmentIdentifier = [cmd[@"attachmentIdentifier"] isKindOfClass:[NSString class]] ? cmd[@"attachmentIdentifier"] : nil;
    if (noteIdentifier.length && attachmentIdentifier.length) {
        failWithCode(@"invalid_request", @"Specify either noteIdentifier or attachmentIdentifier, not both");
    }
    if (!noteIdentifier.length && !attachmentIdentifier.length) {
        failWithCode(@"invalid_request", @"noteIdentifier or attachmentIdentifier is required");
    }

    id attachment = nil;
    if (attachmentIdentifier.length) {
        attachment = resolveCloudObject(attachmentIdentifier, context);
        if (!attachment) {
            id note = resolveNote(attachmentIdentifier, context);
            if (note) {
                attachment = firstAudioAttachmentInNote(note);
            }
        }
        if (!attachment && NCClass(@"ICNote")) {
            NSArray *notes = NCCall1(NCClass(@"ICNote"), @selector(visibleNotesInContext:), context);
            for (id note in notes) {
                id candidate = NCInstance1(note, @selector(attachmentWithIdentifier:), attachmentIdentifier);
                if (candidate) {
                    attachment = candidate;
                    break;
                }
            }
        }
    } else {
        id note = resolveNote(noteIdentifier, context);
        if (!note) {
            failWithCode(@"invalid_request", @"Note not found");
        }
        attachment = firstAudioAttachmentInNote(note);
    }

    if (!attachment) {
        failWithCode(@"invalid_request", @"Audio attachment not found");
    }

    id audioModel = audioModelForAttachment(attachment);
    if (!audioModel) {
        failWithCode(@"invalid_request", @"Attachment is not audio");
    }

    BOOL needsTranscription = NCInstanceBOOL0(audioModel, @selector(needsTranscription));
    id audioDocument = NCInstance0(audioModel, @selector(audioDocument));
    NSString *transcript = nil;
    if (audioDocument && NCResponds(audioDocument, @selector(transcriptAsPlainText))) {
        transcript = NCInstance0(audioDocument, @selector(transcriptAsPlainText));
    }
    if (![transcript isKindOfClass:[NSString class]] || transcript.length == 0) {
        if (needsTranscription) {
            output(@{
                @"status": @"ok",
                @"transcript": [NSNull null],
                @"needsTranscription": @YES,
                @"message": @"Transcript is not available yet",
            });
            return;
        }
        failWithCode(@"invalid_request", @"Transcript is not available for this attachment");
    }

    output(@{
        @"status": @"ok",
        @"transcript": transcript,
        @"needsTranscription": @(needsTranscription),
    });
}

static NSString * const kHashtagInlineUTI = @"com.apple.notes.inlinetextattachment.hashtag";

static NSString *tagDisplayTextFromRequest(NSString *raw) {
    if (![raw isKindOfClass:[NSString class]]) {
        return @"";
    }
    NSString *trimmed = [raw stringByTrimmingCharactersInSet:
        [NSCharacterSet whitespaceAndNewlineCharacterSet]];
    while ([trimmed hasPrefix:@"#"]) {
        trimmed = [trimmed substringFromIndex:1];
    }
    if (!trimmed.length ||
        [trimmed rangeOfCharacterFromSet:
            [NSCharacterSet whitespaceAndNewlineCharacterSet]].location !=
                NSNotFound) {
        return @"";
    }
    return trimmed;
}

static NSString *tagDisplayTextFromAltText(NSString *altText) {
    if (![altText isKindOfClass:[NSString class]] ||
        altText.length < 2 || ![altText hasPrefix:@"#"]) {
        return @"";
    }
    NSString *display = [altText substringFromIndex:1];
    if (!display.length || [display hasPrefix:@"#"] ||
        [display rangeOfCharacterFromSet:
            [NSCharacterSet whitespaceAndNewlineCharacterSet]].location !=
                NSNotFound) {
        return @"";
    }
    return display;
}

static BOOL isExactLegacyASCIIHashtag(
    NSString *altText,
    NSString *token,
    NSString *expectedStandardized
) {
    NSString *display = tagDisplayTextFromAltText(altText);
    if (!display.length || ![token isEqualToString:display]) {
        return NO;
    }
    NSCharacterSet *allowed = [NSCharacterSet
        characterSetWithCharactersInString:
            @"abcdefghijklmnopqrstuvwxyz0123456789_"];
    if ([[display stringByTrimmingCharactersInSet:allowed] length] != 0 ||
        ![display isEqualToString:display.lowercaseString]) {
        return NO;
    }
    NSString *standardized = smartFolderStandardizedTag(display);
    return standardized.length &&
        [standardized isEqualToString:expectedStandardized];
}

static BOOL stringContainsUnicodeControlCharacter(NSString *value) {
    for (NSUInteger index = 0; index < value.length; index++) {
        unichar character = [value characterAtIndex:index];
        if (character <= 0x001F ||
            (character >= 0x007F && character <= 0x009F)) {
            return YES;
        }
    }
    return NO;
}

static NSArray<NSDictionary *> *uniqueTagRequests(NSArray<NSString *> *tags) {
    NSMutableArray<NSDictionary *> *result = [NSMutableArray array];
    NSMutableSet<NSString *> *seen = [NSMutableSet set];
    for (NSString *raw in tags) {
        NSString *display = tagDisplayTextFromRequest(raw);
        // tagDisplayTextFromRequest returns "" for inner whitespace too; name that case.
        NSString *word = [raw isKindOfClass:[NSString class]]
            ? [raw stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"# \t\r\n"]]
            : @"";
        if (!display.length && word.length) {
            failWithCode(@"invalid_request", @"A tag cannot contain spaces or line breaks; write it as one word");
        }
        if (!display.length || display.length > kMaxTagLength ||
            stringContainsUnicodeControlCharacter(display)) {
            failWithCode(
                @"invalid_request",
                @"Every tag must be 1 through 1024 UTF-16 characters with no control characters"
            );
        }
        NSString *standardized = display.length
            ? smartFolderStandardizedTag(display)
            : nil;
        if (!display.length || !standardized.length) {
            failWithCode(
                @"invalid_request",
                @"Every tag must be one native hashtag name without whitespace"
            );
        }
        if ([seen containsObject:standardized]) {
            continue;
        }
        if (result.count >= kMaxTagRequests) {
            failWithCode(
                @"invalid_request",
                @"A tag mutation accepts at most 128 unique tags"
            );
        }
        [seen addObject:standardized];
        [result addObject:@{
            @"requestedDisplay": display,
            @"standardizedContent": standardized,
        }];
    }
    return result;
}

static NSString *ttObjectStringProperty(id obj, NSString *propertyName) {
    if (!obj || !propertyName.length) {
        return @"";
    }
    SEL getter = NSSelectorFromString(propertyName);
    if (NCResponds(obj, getter)) {
        id value = NCInstance0(obj, getter);
        if ([value isKindOfClass:[NSString class]]) {
            return value;
        }
    }
    @try {
        id value = [obj valueForKey:propertyName];
        if ([value isKindOfClass:[NSString class]]) {
            return value;
        }
    } @catch (__unused NSException *exception) {
    }
    return @"";
}

static id inlineAttachmentOnNote(id note, NSString *identifier) {
    if (!note || !identifier.length) {
        return nil;
    }
    id inlineSet = nil;
    @try {
        inlineSet = [note valueForKey:@"inlineAttachments"];
    } @catch (__unused NSException *exception) {
    }
    NSArray *inlines = [inlineSet respondsToSelector:@selector(allObjects)] ? [inlineSet allObjects] : nil;
    for (id attachment in inlines) {
        if ([objectIdentifier(attachment) caseInsensitiveCompare:identifier] == NSOrderedSame) {
            return attachment;
        }
    }
    if (NCResponds(note, @selector(inlineAttachmentWithICTTAttachment:))) {
        Class ttClass = NCClass(@"ICTTAttachment");
        if (ttClass) {
            id tt = ((id (*)(id, SEL))objc_msgSend)([ttClass alloc], @selector(init));
            if (NCResponds(tt, @selector(setAttachmentIdentifier:))) {
                NCInstanceVoid1(tt, @selector(setAttachmentIdentifier:), identifier);
            }
            if (NCResponds(tt, @selector(setAttachmentUTI:))) {
                NCInstanceVoid1(tt, @selector(setAttachmentUTI:), kHashtagInlineUTI);
            }
            id resolved = ((id (*)(id, SEL, id))objc_msgSend)(note, @selector(inlineAttachmentWithICTTAttachment:), tt);
            if (resolved) {
                return resolved;
            }
        }
    }
    return nil;
}

static NSString *inlineHashtagStandardizedIdentity(id inlineAttachment) {
    if (!inlineAttachment || objectMarkedForDeletion(inlineAttachment)) {
        return @"";
    }
    NSString *display = tagDisplayTextFromAltText(
        ttObjectStringProperty(inlineAttachment, @"altText")
    );
    return display.length ? (smartFolderStandardizedTag(display) ?: @"") : @"";
}

static NSArray<NSString *> *tagDisplaysForIdentities(
    NSArray<NSString *> *identities,
    NSDictionary<NSString *, NSString *> *displayByIdentity
) {
    NSMutableArray<NSString *> *result = [NSMutableArray array];
    for (NSString *identity in identities) {
        NSString *display = displayByIdentity[identity];
        if (display.length) {
            [result addObject:display];
        }
    }
    return result;
}

static NSDictionary *activeHashtagGlyphInventory(id note, NSString **errorOut) {
    NSMutableAttributedString *content =
        mergeableAttributedStringContent(noteMergeableString(note));
    if (!content) {
        if (errorOut) {
            *errorOut = @"Could not inspect the note's native attributed string";
        }
        return nil;
    }
    NSMutableArray<NSString *> *keys = [NSMutableArray array];
    NSMutableArray<NSString *> *displays = [NSMutableArray array];
    NSMutableArray<NSValue *> *ranges = [NSMutableArray array];
    NSMutableArray *inlineAttachments = [NSMutableArray array];
    NSMutableArray<NSString *> *tokens = [NSMutableArray array];
    NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
    NSMutableSet<NSString *> *seenIdentifiers = [NSMutableSet set];
    id expectedAccount = noteAccount(note);
    if (!expectedAccount) {
        if (errorOut) {
            *errorOut = @"Could not resolve the hashtag note account";
        }
        return nil;
    }
    __block NSString *inventoryError = nil;
    NSString *fullText = content.string;
    [content enumerateAttributesInRange:NSMakeRange(0, content.length)
                                options:0
                             usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attrs,
                                          NSRange range,
                                          BOOL *stop) {
        if (range.length != 1 ||
            range.location >= fullText.length ||
            [fullText characterAtIndex:range.location] != 0xFFFC) {
            return;
        }
        id ttAttachment = attrs[@"NSAttachment"];
        NSString *uti = ttObjectStringProperty(ttAttachment, @"attachmentUTI");
        if (![uti isEqualToString:kHashtagInlineUTI]) {
            return;
        }
        NSString *attachmentID = ttObjectStringProperty(
            ttAttachment, @"attachmentIdentifier"
        );
        id inlineAttachment = inlineAttachmentOnNote(note, attachmentID);
        NSString *backingID = ttObjectStringProperty(
            inlineAttachment, @"identifier"
        );
        NSString *backingUTI = ttObjectStringProperty(
            inlineAttachment, @"typeUTI"
        );
        NSString *altText = ttObjectStringProperty(
            inlineAttachment, @"altText"
        );
        NSString *display = tagDisplayTextFromAltText(altText);
        NSString *key = inlineHashtagStandardizedIdentity(inlineAttachment);
        NSString *token = ttObjectStringProperty(
            inlineAttachment, @"tokenContentIdentifier"
        );
        id backingNote = nil;
        id backingAccount = nil;
        @try {
            backingNote = [inlineAttachment valueForKey:@"note"];
            backingAccount = [inlineAttachment valueForKey:@"account"];
        } @catch (__unused NSException *exception) {
        }
        if (!attachmentID.length || !inlineAttachment ||
            objectMarkedForDeletion(inlineAttachment) ||
            ![backingID isEqualToString:attachmentID] ||
            ![backingUTI isEqualToString:kHashtagInlineUTI] ||
            !display.length || !key.length || !token.length ||
            !managedObjectsRepresentSameRecord(backingNote, note) ||
            !managedObjectsRepresentSameRecord(
                backingAccount, expectedAccount) ||
            [seenIdentifiers containsObject:backingID]) {
            inventoryError = @"Native hashtag glyph/backing metadata is not a one-to-one canonical relationship";
            *stop = YES;
            return;
        }
        [seenIdentifiers addObject:backingID];
        [keys addObject:key];
        [displays addObject:display];
        [ranges addObject:[NSValue valueWithRange:range]];
        [inlineAttachments addObject:inlineAttachment];
        [tokens addObject:token];
        [identifiers addObject:backingID];
    }];
    if (inventoryError.length) {
        if (errorOut) {
            *errorOut = inventoryError;
        }
        return nil;
    }
    id inlineSet = nil;
    @try {
        inlineSet = [note valueForKey:@"inlineAttachments"];
    } @catch (__unused NSException *exception) {
    }
    NSArray *allInlineAttachments =
        [inlineSet respondsToSelector:@selector(allObjects)]
            ? [inlineSet allObjects]
            : @[];
    NSMutableSet<NSString *> *activeBackingIdentifiers =
        [NSMutableSet set];
    NSUInteger activeBackingCount = 0;
    for (id inlineAttachment in allInlineAttachments) {
        if (objectMarkedForDeletion(inlineAttachment) ||
            ![ttObjectStringProperty(inlineAttachment, @"typeUTI")
                isEqualToString:kHashtagInlineUTI]) {
            continue;
        }
        NSString *backingID = ttObjectStringProperty(
            inlineAttachment, @"identifier"
        );
        id backingNote = nil;
        id backingAccount = nil;
        @try {
            backingNote = [inlineAttachment valueForKey:@"note"];
            backingAccount = [inlineAttachment valueForKey:@"account"];
        } @catch (__unused NSException *exception) {
        }
        activeBackingCount += 1;
        if (!backingID.length ||
            [activeBackingIdentifiers containsObject:backingID] ||
            ![seenIdentifiers containsObject:backingID] ||
            !managedObjectsRepresentSameRecord(backingNote, note) ||
            !managedObjectsRepresentSameRecord(
                backingAccount, expectedAccount)) {
            if (errorOut) {
                *errorOut = @"Native hashtag glyph/backing metadata is not a one-to-one note/account relationship";
            }
            return nil;
        }
        [activeBackingIdentifiers addObject:backingID];
    }
    if (activeBackingCount != seenIdentifiers.count ||
        activeBackingIdentifiers.count != seenIdentifiers.count) {
        if (errorOut) {
            *errorOut = @"Native hashtag glyph/backing counts do not match";
        }
        return nil;
    }
    return @{
        @"content": content,
        @"keys": keys,
        @"displays": displays,
        @"ranges": ranges,
        @"inlineAttachments": inlineAttachments,
        @"tokens": tokens,
        @"identifiers": identifiers,
    };
}

static NSDictionary *verifyTagState(
    id note,
    NSArray<NSString *> *requestedIdentities,
    NSArray<NSString *> *addedIdentities,
    NSDictionary<NSString *, NSString *> *displayByIdentity,
    NSDictionary<NSString *, NSString *> *expectedTokens,
    NSString **errorOut
) {
    NSString *inventoryError = nil;
    NSDictionary *inventory = activeHashtagGlyphInventory(
        note, &inventoryError
    );
    if (!inventory) {
        if (errorOut) {
            *errorOut = inventoryError ?: @"Could not inspect native hashtags";
        }
        return nil;
    }
    NSArray<NSString *> *allKeys = inventory[@"keys"];
    NSArray<NSValue *> *allRanges = inventory[@"ranges"];
    NSArray<NSString *> *allTokens = inventory[@"tokens"];
    NSAttributedString *content = inventory[@"content"];
    NSMutableDictionary<NSString *, NSNumber *> *identityOccurrences =
        [NSMutableDictionary dictionary];
    for (NSString *identity in requestedIdentities) {
        identityOccurrences[identity] = @0;
    }
    for (NSString *key in allKeys) {
        if (identityOccurrences[key] != nil) {
            identityOccurrences[key] = @(
                [identityOccurrences[key] unsignedIntegerValue] + 1
            );
        }
    }
    if (expectedTokens) {
        if (allTokens.count != allKeys.count) {
            if (errorOut) {
                *errorOut = @"Could not verify native hashtag token identifiers";
            }
            return nil;
        }
        for (NSUInteger index = 0; index < allKeys.count; index++) {
            NSString *expected = expectedTokens[allKeys[index]];
            if (expected && ![allTokens[index] isEqualToString:expected]) {
                if (errorOut) {
                    *errorOut = [NSString stringWithFormat:
                        @"Hashtag '%@' has a noncanonical token identifier",
                        allKeys[index]];
                }
                return nil;
            }
        }
    }
    NSMutableArray<NSString *> *persistedTags = [NSMutableArray array];
    NSMutableArray<NSString *> *duplicateTags = [NSMutableArray array];
    NSMutableDictionary<NSString *, NSNumber *> *occurrences =
        [NSMutableDictionary dictionary];
    NSMutableDictionary<NSString *, NSString *> *publicTokens =
        [NSMutableDictionary dictionary];
    for (NSString *identity in requestedIdentities) {
        NSString *display = displayByIdentity[identity] ?: identity;
        NSUInteger count = [identityOccurrences[identity] unsignedIntegerValue];
        if (count == 0) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Requested hashtag '%@' did not persist", display];
            }
            return nil;
        }
        [persistedTags addObject:display];
        occurrences[display] = @(count);
        NSString *token = expectedTokens[identity];
        if (token.length) {
            publicTokens[display] = token;
        }
        if (count > 1) {
            [duplicateTags addObject:display];
        }
    }

    NSMutableSet<NSString *> *requestedSet = [NSMutableSet
        setWithArray:requestedIdentities];
    NSUInteger firstRequestedGlyphIndex = NSNotFound;
    for (NSUInteger index = 0; index < allKeys.count; index++) {
        if ([requestedSet containsObject:allKeys[index]]) {
            firstRequestedGlyphIndex = index;
            break;
        }
    }
    BOOL placementVerified =
        firstRequestedGlyphIndex != NSNotFound &&
        allRanges.count == allKeys.count;
    if (addedIdentities.count) {
        if (allKeys.count < addedIdentities.count ||
            allRanges.count != allKeys.count) {
            placementVerified = NO;
        } else {
            NSRange suffix = NSMakeRange(
                allKeys.count - addedIdentities.count,
                addedIdentities.count
            );
            NSArray<NSString *> *persistedSuffix = [allKeys subarrayWithRange:suffix];
            placementVerified = [persistedSuffix
                isEqualToArray:addedIdentities];
            for (NSString *identity in addedIdentities) {
                if ([identityOccurrences[identity] unsignedIntegerValue] != 1) {
                    placementVerified = NO;
                }
            }
        }
    }
    if (placementVerified) {
        NSRange firstRange = [allRanges[firstRequestedGlyphIndex] rangeValue];
        NSMutableIndexSet *hashtagLocations = [NSMutableIndexSet indexSet];
        for (NSValue *rangeValue in allRanges) {
            [hashtagLocations addIndex:rangeValue.rangeValue.location];
        }
        NSString *text = content.string;
        NSCharacterSet *whitespace =
            [NSCharacterSet whitespaceAndNewlineCharacterSet];
        for (NSUInteger index = firstRange.location;
             index < text.length;
             index++) {
            unichar character = [text characterAtIndex:index];
            if ([whitespace characterIsMember:character]) {
                continue;
            }
            if (character == 0xFFFC &&
                [hashtagLocations containsIndex:index]) {
                continue;
            }
            placementVerified = NO;
            break;
        }
    }
    if (!placementVerified) {
        if (errorOut) {
            *errorOut = @"Requested hashtag pills are not at the end of the note";
        }
        return nil;
    }
    return @{
        @"persisted": @YES,
        @"persistedTags": persistedTags,
        @"tagOccurrences": occurrences,
        @"duplicateTags": duplicateTags,
        @"placementVerified": @YES,
        @"tokenIdentifiers": publicTokens,
        @"tokenIdentifiersVerified": expectedTokens ? @YES : @NO,
    };
}

static BOOL nativeTagQueryContainsNote(
    id note,
    NSArray<NSString *> *standardizedIdentities,
    BOOL allowMissingTag,
    id context,
    BOOL *containsOut,
    NSString **errorOut
) {
    id account = noteAccount(note);
    if (!account || ![account isKindOfClass:[NSManagedObject class]]) {
        if (errorOut) {
            *errorOut = @"Could not resolve the hashtag account";
        }
        return NO;
    }
    NSMutableSet *objectIDs = [NSMutableSet set];
    for (NSString *standardized in standardizedIdentities) {
        NSString *lookupError = nil;
        NSArray *matches = smartFolderTagsMatching(
            standardized, account, context, YES, &lookupError
        );
        if (!matches) {
            if (errorOut) {
                *errorOut = lookupError ?: @"Could not query native hashtags";
            }
            return NO;
        }
        if (matches.count > 1) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Hashtag '%@' is ambiguous in the note account",
                    standardized];
            }
            return NO;
        }
        if (matches.count == 0) {
            if (allowMissingTag) {
                if (containsOut) {
                    *containsOut = NO;
                }
                return YES;
            }
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Hashtag '%@' is missing in the note account",
                    standardized];
            }
            return NO;
        }
        id objectID = [matches.firstObject objectID];
        if (!objectID) {
            if (errorOut) {
                *errorOut = @"Resolved hashtag has no managed-object ID";
            }
            return NO;
        }
        [objectIDs addObject:objectID];
    }

    Class selectionClass = NCClass(@"ICTagSelection");
    id selection = NCAllocInit2(
        selectionClass,
        @selector(initWithManagedObjectContext:includedObjectIDs:),
        context,
        objectIDs
    );
    NSURL *accountObjectIDURL = [[account objectID] URIRepresentation];
    if (!selection || !accountObjectIDURL ||
        !NCResponds(selection, @selector(setAccountObjectIDURL:))) {
        if (errorOut) {
            *errorOut = @"NotesShared tag selection is unavailable";
        }
        return NO;
    }
    NCInstanceVoid1(
        selection, @selector(setAccountObjectIDURL:), accountObjectIDURL
    );
    if (!NCInstanceBOOL0(selection, @selector(isValid)) ||
        NCInstanceBOOL0(selection, @selector(isEmpty))) {
        if (errorOut) {
            *errorOut = @"NotesShared rejected the account-scoped tag selection";
        }
        return NO;
    }

    Class queryClass = NCClass(@"ICQueryObjC");
    id query = NCCall1(
        queryClass,
        @selector(objc_queryForNotesMatchingTagSelection:),
        selection
    );
    Class controllerClass = NCClass(@"ICQueryResultsControllerObjC");
    id controller = NCAllocInit2(
        controllerClass,
        @selector(initWithManagedObjectContext:query:),
        context,
        query
    );
    if (!query || !NCInstance0(query, @selector(predicate)) || !controller ||
        !NCResponds(controller, @selector(performFetch))) {
        if (errorOut) {
            *errorOut = @"NotesShared native tag query is unavailable";
        }
        return NO;
    }
    id results = NCInstance0(controller, @selector(performFetch));
    if (![results conformsToProtocol:@protocol(NSFastEnumeration)]) {
        if (errorOut) {
            *errorOut = @"NotesShared native tag query returned no readable results";
        }
        return NO;
    }
    id noteObjectID = [note isKindOfClass:[NSManagedObject class]]
        ? [(NSManagedObject *)note objectID]
        : nil;
    for (id candidate in results) {
        id candidateObjectID = [candidate isKindOfClass:[NSManagedObjectID class]]
            ? candidate
            : ([candidate isKindOfClass:[NSManagedObject class]]
                ? [(NSManagedObject *)candidate objectID]
                : nil);
        if (noteObjectID && [candidateObjectID isEqual:noteObjectID]) {
            if (containsOut) {
                *containsOut = YES;
            }
            return YES;
        }
    }
    if (containsOut) {
        *containsOut = NO;
    }
    return YES;
}

static BOOL nativeTagQueryMatchesNote(
    id note,
    NSArray<NSString *> *requestedIdentities,
    id context,
    NSString **errorOut
) {
    BOOL contains = NO;
    if (!nativeTagQueryContainsNote(
            note,
            requestedIdentities,
            NO,
            context,
            &contains,
            errorOut)) {
        return NO;
    }
    if (!contains) {
        if (errorOut) {
            *errorOut = @"Apple's native tag query did not match the tagged note";
        }
        return NO;
    }
    return YES;
}

static NSDictionary *verifyPersistedTags(
    NSString *identifier,
    NSArray<NSString *> *requestedIdentities,
    NSArray<NSString *> *addedIdentities,
    NSDictionary<NSString *, NSString *> *displayByIdentity,
    NSDictionary<NSString *, NSString *> *expectedTokens
) {
    NSString *verifyPath = nil;
    NSString *verifyError = nil;
    NSManagedObjectContext *verifyContext =
        buildManagedObjectContext(&verifyPath, &verifyError);
    if (!verifyContext) {
        return @{
            @"error": verifyError ?: @"Could not create a fresh verification context",
        };
    }
    id note = resolveNote(identifier, verifyContext);
    if (!note || objectMarkedForDeletion(note)) {
        return @{ @"error": @"Note disappeared after hashtag mutation" };
    }
    NSString *error = nil;
    NSDictionary *verified = verifyTagState(
        note,
        requestedIdentities,
        addedIdentities,
        displayByIdentity,
        expectedTokens,
        &error
    );
    if (!verified) {
        return @{
            @"error": error ?: @"Could not verify persisted hashtags",
        };
    }
    if (!nativeTagQueryMatchesNote(
            note,
            requestedIdentities,
            verifyContext,
            &error)) {
        return @{
            @"error": error ?: @"Could not verify Apple's native tag query",
        };
    }
    NSMutableDictionary *result = [verified mutableCopy];
    result[@"nativeTagQueryVerified"] = @YES;
    return result;
}

static NSDictionary *verifyPersistedTagRemoval(
    NSString *identifier,
    NSArray<NSString *> *requestedIdentities,
    NSDictionary<NSString *, NSString *> *displayByIdentity,
    NSArray<NSString *> *expectedRemainingIdentifiers
) {
    NSString *verifyPath = nil;
    NSString *verifyError = nil;
    NSManagedObjectContext *verifyContext =
        buildManagedObjectContext(&verifyPath, &verifyError);
    if (!verifyContext) {
        return @{
            @"error": verifyError ?: @"Could not create a fresh verification context",
        };
    }
    id note = resolveNote(identifier, verifyContext);
    if (!note || objectMarkedForDeletion(note)) {
        return @{ @"error": @"Note disappeared after hashtag removal" };
    }
    NSString *inventoryError = nil;
    NSDictionary *inventory = activeHashtagGlyphInventory(
        note, &inventoryError
    );
    if (!inventory) {
        return @{
            @"error": inventoryError ?: @"Could not inspect persisted hashtags",
        };
    }
    if (![inventory[@"identifiers"]
            isEqualToArray:expectedRemainingIdentifiers]) {
        return @{
            @"error": @"Unrelated hashtag order changed during removal",
        };
    }
    NSCountedSet<NSString *> *counts = [[NSCountedSet alloc]
        initWithArray:inventory[@"keys"]];
    NSMutableDictionary<NSString *, NSNumber *> *publicCounts =
        [NSMutableDictionary dictionary];
    for (NSString *identity in requestedIdentities) {
        NSString *display = displayByIdentity[identity] ?: identity;
        NSUInteger count = [counts countForObject:identity];
        publicCounts[display] = @(count);
        if (count != 0) {
            return @{
                @"error": [NSString stringWithFormat:
                    @"Hashtag '%@' still exists after removal", display],
            };
        }
        BOOL contains = NO;
        NSString *queryError = nil;
        if (!nativeTagQueryContainsNote(
                note,
                @[identity],
                YES,
                verifyContext,
                &contains,
                &queryError)) {
            return @{
                @"error": queryError ?:
                    @"Could not verify Apple's native tag query exclusion",
            };
        }
        if (contains) {
            return @{
                @"error": [NSString stringWithFormat:
                    @"Apple's native tag query still matches removed hashtag '%@'",
                    display],
            };
        }
    }
    return @{
        @"persisted": @YES,
        @"tagOccurrences": publicCounts,
        @"removalVerified": @YES,
        @"nativeTagQueryExcluded": @YES,
    };
}

static void outputTagVerificationFailure(
    NSString *message,
    NSString *identifier,
    BOOL committed
) {
    NSMutableDictionary *response = [@{
        @"status": @"error",
        @"code": @"verification_failed",
        @"message": message ?: @"Hashtag verification failed",
        @"identifier": identifier ?: @"",
    } mutableCopy];
    if (committed) {
        response[@"committed"] = @YES;
        response[@"indeterminate"] = @YES;
    }
    output(response);
    exit(1);
}

/// Fails a tag change after its save when a test asks for it. Call only right after the commit check.
static void injectTagTestFailures(BOOL committed, BOOL changed, NSString *noteIdentifier) {
    if (committed && privateTestFailureEnabled(@"NOTESCTL_PRIVATE_TEST_TAG_THROW_AFTER_SAVE")) {
        [NSException raise:@"NotesctlInjectedTagPostSaveFailure"
                    format:@"Injected exception after hashtag save"];
    }
    if (privateTestFailureEnabled(@"NOTESCTL_PRIVATE_TEST_TAG_VERIFY_FAILURE")) {
        outputTagVerificationFailure(
            @"Forced hashtag verification failure after mutation phase",
            noteIdentifier,
            changed
        );
    }
}

static id ensureHashtagManagedObject(NSString *displayText, id note) {
    id account = noteAccount(note);
    if (!account) {
        return nil;
    }
    Class hashtagClass = NCClass(@"ICHashtag");
    if (!hashtagClass || !NCClassResponds(hashtagClass, @selector(hashtagWithDisplayText:account:createIfNecessary:))) {
        return nil;
    }
    id hashtag = NCCall3(
        hashtagClass,
        @selector(hashtagWithDisplayText:account:createIfNecessary:),
        displayText,
        account,
        YES
    );
    if (hashtag) {
        bumpCloudChangeCount(hashtag, @"notesctl hashtag");
    }
    return hashtag;
}

static NSDictionary *resolveCanonicalTagForNote(
    NSString *requestedDisplay,
    NSString *standardized,
    id note,
    id context
) {
    id account = noteAccount(note);
    if (!account || !standardized.length) {
        failWithCode(
            @"not_implemented",
            @"Could not standardize the hashtag in the note account"
        );
    }
    NSString *lookupError = nil;
    NSArray *matches = smartFolderTagsMatching(
        standardized, account, context, YES, &lookupError
    );
    if (!matches) {
        failWithCode(
            @"verification_failed",
            lookupError ?: @"Could not query native hashtags"
        );
    }
    if (matches.count > 1) {
        failWithCode(
            @"conflict",
            [NSString stringWithFormat:
                @"Tag #%@ is ambiguous in the note account",
                requestedDisplay]
        );
    }
    id hashtag = matches.firstObject ?:
        ensureHashtagManagedObject(requestedDisplay, note);
    id hashtagAccount = nil;
    @try {
        hashtagAccount = [hashtag valueForKey:@"account"];
    } @catch (__unused NSException *exception) {
    }
    NSString *persistedStandardized = smartFolderTagValue(
        hashtag, @"standardizedContent"
    );
    NSString *persistedDisplay = smartFolderTagValue(
        hashtag, @"displayText"
    );
    NSString *displayStandardized = persistedDisplay.length
        ? smartFolderStandardizedTag(persistedDisplay)
        : nil;
    if (!hashtag ||
        !managedObjectsRepresentSameRecord(hashtagAccount, account) ||
        ![persistedStandardized isEqualToString:standardized] ||
        ![displayStandardized isEqualToString:standardized]) {
        failWithCode(
            @"verification_failed",
            [NSString stringWithFormat:
                @"Tag #%@ did not resolve to the account's canonical identifier",
                requestedDisplay]
        );
    }
    if (!matches.count &&
        ![persistedDisplay isEqualToString:requestedDisplay]) {
        failWithCode(
            @"verification_failed",
            @"Apple changed the requested hashtag display spelling"
        );
    }
    return @{
        @"hashtag": hashtag,
        @"tokenContentIdentifier": standardized,
        @"displayText": persistedDisplay,
    };
}

static id createInlineHashtagAttachment(
    id note,
    NSString *displayText,
    id hashtag,
    NSString *tokenContentIdentifier,
    __unused id context
) {
    NSString *inlineID = [[NSUUID UUID] UUIDString].uppercaseString;
    Class inlineClass = NCClass(@"ICInlineAttachment");
    id inlineAttachment = nil;
    @try {
        inlineAttachment = NCCall4(
            inlineClass,
            @selector(newHashtagAttachmentWithIdentifier:forHashtag:note:parentAttachment:),
            inlineID,
            hashtag,
            note,
            nil
        );
    } @catch (NSException *exception) {
        failException(@"Could not create inline hashtag attachment", exception);
    }
    NSString *expectedAltText = [NSString stringWithFormat:
        @"#%@", displayText];
    id returnedNote = nil;
    id returnedAccount = nil;
    @try {
        returnedNote = [inlineAttachment valueForKey:@"note"];
        returnedAccount = [inlineAttachment valueForKey:@"account"];
    } @catch (__unused NSException *exception) {
    }
    if (!inlineAttachment ||
        ![inlineAttachment isKindOfClass:inlineClass] ||
        !managedObjectsRepresentSameRecord(returnedNote, note) ||
        !managedObjectsRepresentSameRecord(
            returnedAccount, noteAccount(note)) ||
        ![ttObjectStringProperty(inlineAttachment, @"identifier")
            isEqualToString:inlineID] ||
        ![ttObjectStringProperty(inlineAttachment, @"typeUTI")
            isEqualToString:kHashtagInlineUTI] ||
        ![ttObjectStringProperty(inlineAttachment, @"altText")
            isEqualToString:expectedAltText] ||
        ![ttObjectStringProperty(inlineAttachment, @"tokenContentIdentifier")
            isEqualToString:tokenContentIdentifier]) {
        failWithCode(
            @"verification_failed",
            @"Apple's hashtag factory returned noncanonical metadata"
        );
    }
    bumpCloudChangeCount(inlineAttachment, @"notesctl hashtag");
    return inlineAttachment;
}

static BOOL repairInlineHashtagToken(
    id inlineAttachment,
    NSString *displayText,
    NSString *expectedToken
) {
    NSString *current = ttObjectStringProperty(
        inlineAttachment, @"tokenContentIdentifier"
    );
    if ([current isEqualToString:expectedToken]) {
        return NO;
    }
    NSString *altText = ttObjectStringProperty(inlineAttachment, @"altText");
    if (!isExactLegacyASCIIHashtag(
            altText, current, expectedToken)) {
        failWithCode(
            @"verification_failed",
            [NSString stringWithFormat:
                @"Hashtag '%@' has an unrelated token identifier",
                displayText]
        );
    }
    @try {
        [inlineAttachment setValue:expectedToken
                            forKey:@"tokenContentIdentifier"];
        NSEntityDescription *entity =
            [(NSManagedObject *)inlineAttachment entity];
        if (entity.attributesByName[@"modificationDate"]) {
            [inlineAttachment setValue:[NSDate date]
                                forKey:@"modificationDate"];
        }
        bumpCloudChangeCount(
            inlineAttachment, @"notesctl canonical hashtag token"
        );
    } @catch (NSException *exception) {
        failException(@"Could not repair native hashtag token", exception);
    }
    return YES;
}

static void refreshNoteHashtags(id note) {
    Class controllerClass = NCClass(@"ICHashtagController");
    if (controllerClass &&
        NCClassResponds(controllerClass, @selector(alloc)) &&
        [controllerClass instancesRespondToSelector:@selector(initWithNote:)] &&
        [controllerClass instancesRespondToSelector:@selector(updateNoteHashtags)]) {
        @try {
            id controller = ((id (*)(id, SEL, id))objc_msgSend)([controllerClass alloc], @selector(initWithNote:), note);
            if (controller) {
                NCInstanceVoid0(controller, @selector(updateNoteHashtags));
            }
        } @catch (__unused NSException *exception) {
        }
    }
    if (NCResponds(note, @selector(ensureHashtagsExistInDestinationAccount))) {
        @try {
            NCInstanceVoid0(note, @selector(ensureHashtagsExistInDestinationAccount));
        } @catch (__unused NSException *exception) {
        }
    }
}

static void appendHashtagGlyphsAtEnd(id note, NSArray<NSAttributedString *> *glyphs) {
    if (!glyphs.count) {
        return;
    }
    id mergeable = noteMergeableString(note);
    if (!mergeable || ![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
        failWithCode(@"internal_error", @"Note text storage is not editable in this process");
    }
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    NSUInteger length = content.length;
    NSMutableAttributedString *insertion = [[NSMutableAttributedString alloc] init];
    [insertion appendAttributedString:paragraphBreakClosingBody(content)];
    for (NSAttributedString *glyph in glyphs) {
        [insertion appendAttributedString:glyph];
        [insertion appendAttributedString:[[NSAttributedString alloc] initWithString:@" "]];
    }
    ((void (*)(id, SEL, NSRange, id))objc_msgSend)(mergeable, @selector(replaceCharactersInRange:withAttributedString:), NSMakeRange(length, 0), insertion);
}

static NSDictionary *planHashtagRemoval(
    NSDictionary *inventory,
    NSSet<NSString *> *wanted,
    NSString **errorOut
) {
    NSArray<NSString *> *identities = inventory[@"keys"];
    NSArray<NSString *> *displays = inventory[@"displays"];
    NSArray<NSString *> *tokens = inventory[@"tokens"];
    NSArray<NSValue *> *ranges = inventory[@"ranges"];
    NSArray *inlineAttachments = inventory[@"inlineAttachments"];
    if (identities.count != displays.count ||
        identities.count != tokens.count ||
        identities.count != ranges.count ||
        identities.count != inlineAttachments.count) {
        if (errorOut) {
            *errorOut = @"Could not correlate native hashtag removal state";
        }
        return nil;
    }
    NSMutableArray<NSValue *> *rangesToDelete = [NSMutableArray array];
    NSMutableArray *attachmentsToDelete = [NSMutableArray array];
    NSMutableDictionary<NSString *, NSNumber *> *removedCounts =
        [NSMutableDictionary dictionary];
    NSMutableArray<NSString *> *remainingIdentifiers = [NSMutableArray array];
    NSArray<NSString *> *allIdentifiers = inventory[@"identifiers"];
    for (NSUInteger index = 0; index < identities.count; index++) {
        NSString *identity = identities[index];
        if (![wanted containsObject:identity]) {
            [remainingIdentifiers addObject:allIdentifiers[index]];
            continue;
        }
        id inlineAttachment = inlineAttachments[index];
        NSString *token = tokens[index];
        NSString *altText = ttObjectStringProperty(
            inlineAttachment, @"altText"
        );
        if (![token isEqualToString:identity] &&
            !isExactLegacyASCIIHashtag(altText, token, identity)) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Hashtag '%@' has an unrelated token identifier",
                    displays[index]];
            }
            return nil;
        }
        removedCounts[identity] = @(
            [removedCounts[identity] unsignedIntegerValue] + 1
        );
        [rangesToDelete addObject:ranges[index]];
        [attachmentsToDelete addObject:inlineAttachment];
    }
    return @{
        @"ranges": rangesToDelete,
        @"inlineAttachments": attachmentsToDelete,
        @"removedCounts": removedCounts,
        @"remainingIdentifiers": remainingIdentifiers,
    };
}

static void applyHashtagRemoval(
    id note,
    NSDictionary *plan,
    NSManagedObjectContext *context
) {
    id mergeable = noteMergeableString(note);
    if (!mergeable || ![mergeable respondsToSelector:
            @selector(replaceCharactersInRange:withAttributedString:)]) {
        failWithCode(
            @"internal_error", @"Note text storage is not editable in this process"
        );
    }
    NSArray<NSValue *> *ranges = [plan[@"ranges"]
        sortedArrayUsingComparator:^NSComparisonResult(NSValue *left, NSValue *right) {
            NSUInteger lhs = left.rangeValue.location;
            NSUInteger rhs = right.rangeValue.location;
            return lhs < rhs ? NSOrderedDescending :
                (lhs > rhs ? NSOrderedAscending : NSOrderedSame);
        }];
    for (NSValue *rangeValue in ranges) {
        ((void (*)(id, SEL, NSRange, id))objc_msgSend)(
            mergeable,
            @selector(replaceCharactersInRange:withAttributedString:),
            rangeValue.rangeValue,
            [[NSAttributedString alloc] initWithString:@""]
        );
    }
    for (id inlineAttachment in plan[@"inlineAttachments"]) {
        if (NCResponds(inlineAttachment, @selector(markForDeletion))) {
            NCInstanceVoid0(inlineAttachment, @selector(markForDeletion));
        } else {
            [context deleteObject:inlineAttachment];
        }
    }
}

static void handleTagMutation(NSString *action, NSDictionary *cmd, id context) {
    NSString *identifier = cmd[@"identifier"];
    if (![identifier isKindOfClass:[NSString class]] || identifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    NSArray<NSString *> *tags = stringArray(cmd[@"tags"], @"tags");
    if (!tags.count) {
        failWithCode(@"invalid_request", @"tags is required");
    }

    NSString *capabilityReason = nativeTagCapabilityReason(context);
    if (capabilityReason.length) {
        failWithCode(@"not_implemented", capabilityReason);
    }

    id note = resolveNote(identifier, context);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    NSString *noteIdentifier = objectIdentifier(note) ?: identifier;
    BOOL committed = NO;

    NSArray<NSDictionary *> *requests = uniqueTagRequests(tags);
    if (!requests.count) {
        failWithCode(@"invalid_request", @"tags is required");
    }
    NSMutableArray<NSString *> *requestedIdentities =
        [NSMutableArray array];
    NSMutableDictionary<NSString *, NSString *> *requestedDisplayByIdentity =
        [NSMutableDictionary dictionary];
    for (NSDictionary *request in requests) {
        NSString *identity = request[@"standardizedContent"];
        NSString *display = request[@"requestedDisplay"];
        [requestedIdentities addObject:identity];
        requestedDisplayByIdentity[identity] = display;
    }

    @try {
        if ([action isEqualToString:@"add_tags"]) {
            NSString *inventoryError = nil;
            NSDictionary *beforeInventory = activeHashtagGlyphInventory(
                note, &inventoryError
            );
            if (!beforeInventory) {
                failWithCode(
                    @"verification_failed",
                    inventoryError ?: @"Could not inspect existing native hashtags"
                );
            }
            NSCountedSet<NSString *> *beforeCounts = [[NSCountedSet alloc]
                initWithArray:beforeInventory[@"keys"]];
            NSArray<NSString *> *beforeKeys = beforeInventory[@"keys"];
            NSArray<NSString *> *beforeDisplays = beforeInventory[@"displays"];
            NSArray *beforeAttachments = beforeInventory[@"inlineAttachments"];
            NSArray<NSString *> *beforeTokens = beforeInventory[@"tokens"];
            NSMutableArray<NSString *> *alreadyPresentIdentities =
                [NSMutableArray array];
            NSMutableArray<NSString *> *addedIdentities =
                [NSMutableArray array];
            NSMutableDictionary<NSString *, NSString *> *expectedTokens =
                [NSMutableDictionary dictionary];
            NSMutableDictionary<NSString *, NSString *> *displayByIdentity =
                [NSMutableDictionary dictionary];
            NSMutableDictionary<NSString *, id> *resolvedHashtags =
                [NSMutableDictionary dictionary];
            for (NSDictionary *request in requests) {
                NSString *identity = request[@"standardizedContent"];
                NSString *requestedDisplay = request[@"requestedDisplay"];
                NSUInteger existingIndex = [beforeKeys indexOfObject:identity];
                NSString *preferredDisplay =
                    existingIndex != NSNotFound &&
                    existingIndex < beforeDisplays.count
                        ? beforeDisplays[existingIndex]
                        : requestedDisplay;
                NSDictionary *resolved = resolveCanonicalTagForNote(
                    preferredDisplay, identity, note, context
                );
                NSString *expected = resolved[@"tokenContentIdentifier"];
                if (!expected.length) {
                    failWithCode(
                        @"verification_failed",
                        @"Native hashtag has no canonical token identifier"
                    );
                }
                expectedTokens[identity] = expected;
                displayByIdentity[identity] = resolved[@"displayText"];
                resolvedHashtags[identity] = resolved[@"hashtag"];
                if ([beforeCounts countForObject:identity] > 0) {
                    [alreadyPresentIdentities addObject:identity];
                } else {
                    [addedIdentities addObject:identity];
                }
            }
            if (alreadyPresentIdentities.count) {
                NSString *placementError = nil;
                if (!verifyTagState(
                        note,
                        alreadyPresentIdentities,
                        @[],
                        displayByIdentity,
                        nil,
                        &placementError)) {
                    failWithCode(
                        @"verification_failed",
                        placementError ?:
                            @"Existing requested hashtags are not at the end of the note"
                    );
                }
            }

            NSMutableArray *repairAttachments = [NSMutableArray array];
            NSMutableArray<NSString *> *repairedIdentities =
                [NSMutableArray array];
            NSMutableSet<NSString *> *reportedRepairs = [NSMutableSet set];
            if (beforeKeys.count != beforeAttachments.count ||
                beforeKeys.count != beforeTokens.count) {
                failWithCode(
                    @"verification_failed",
                    @"Could not correlate existing hashtag glyphs and tokens"
                );
            }
            for (NSUInteger index = 0; index < beforeKeys.count; index++) {
                NSString *tag = beforeKeys[index];
                NSString *expected = expectedTokens[tag];
                if (!expected || [beforeTokens[index] isEqualToString:expected]) {
                    continue;
                }
                NSString *current = beforeTokens[index];
                id inlineAttachment = beforeAttachments[index];
                if (!isExactLegacyASCIIHashtag(
                        ttObjectStringProperty(inlineAttachment, @"altText"),
                        current,
                        expected)) {
                    failWithCode(
                        @"verification_failed",
                        [NSString stringWithFormat:
                            @"Hashtag '%@' has an unrelated token identifier",
                            displayByIdentity[tag] ?: beforeDisplays[index]]
                    );
                }
                [repairAttachments addObject:inlineAttachment];
                if (![reportedRepairs containsObject:tag]) {
                    [reportedRepairs addObject:tag];
                    [repairedIdentities addObject:tag];
                }
            }

            NSMutableArray<NSAttributedString *> *glyphs = [NSMutableArray array];
            BOOL changed =
                addedIdentities.count > 0 || repairAttachments.count > 0;
            if (changed) {
                NCInstanceVoid0(note, @selector(beginEditing));
            }
            for (id inlineAttachment in repairAttachments) {
                NSString *tag = inlineHashtagStandardizedIdentity(
                    inlineAttachment
                );
                if (!repairInlineHashtagToken(
                        inlineAttachment,
                        displayByIdentity[tag] ?: tag,
                        expectedTokens[tag])) {
                    failWithCode(
                        @"verification_failed",
                        @"Planned hashtag token repair did not change the token"
                    );
                }
            }
            for (NSString *tag in addedIdentities) {
                id inlineAttachment = createInlineHashtagAttachment(
                    note,
                    displayByIdentity[tag],
                    resolvedHashtags[tag],
                    expectedTokens[tag],
                    context
                );
                if (!inlineAttachment) {
                    failWithCode(@"internal_error", @"Could not create inline hashtag attachment");
                }
                NSAttributedString *glyph = attachmentGlyphAttributedString(inlineAttachment);
                if (!glyph) {
                    failWithCode(@"internal_error", @"Could not build hashtag inline glyph");
                }
                [glyphs addObject:glyph];
            }
            if (changed) {
                if (glyphs.count) {
                    appendHashtagGlyphsAtEnd(note, glyphs);
                }
                refreshNoteHashtags(note);
                if (NCResponds(note, @selector(didChangeNoteText))) {
                    NCInstanceVoid0(note, @selector(didChangeNoteText));
                }
                NCInstanceVoid0(note, @selector(endEditing));
                if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
                    ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, NO);
                }
                stampNoteDates(note, NO);
                bumpCloudChangeCount(note, @"notesctl tags");
                saveContext(context);
                committed = YES;
            }
            injectTagTestFailures(committed, changed, noteIdentifier);
            NSDictionary *verified = verifyPersistedTags(
                noteIdentifier,
                requestedIdentities,
                addedIdentities,
                displayByIdentity,
                expectedTokens
            );
            NSString *verificationError = [verified[@"error"]
                isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
            if (verificationError.length) {
                outputTagVerificationFailure(
                    verificationError,
                    noteIdentifier,
                    changed
                );
            }
            NSMutableDictionary *response = [verified mutableCopy];
            response[@"status"] = @"updated";
            response[@"identifier"] = noteIdentifier;
            response[@"tags"] = tagDisplaysForIdentities(
                requestedIdentities, displayByIdentity
            );
            response[@"changed"] = @(changed);
            response[@"added"] = tagDisplaysForIdentities(
                addedIdentities, displayByIdentity
            );
            response[@"repaired"] = tagDisplaysForIdentities(
                repairedIdentities, displayByIdentity
            );
            response[@"alreadyPresent"] = tagDisplaysForIdentities(
                alreadyPresentIdentities, displayByIdentity
            );
            response[@"placement"] = @"end";
            output(response);
            return;
        }

        if ([action isEqualToString:@"remove_tags"]) {
            NSString *inventoryError = nil;
            NSDictionary *beforeInventory = activeHashtagGlyphInventory(
                note, &inventoryError
            );
            if (!beforeInventory) {
                failWithCode(
                    @"verification_failed",
                    inventoryError ?: @"Could not inspect existing native hashtags"
                );
            }
            id account = noteAccount(note);
            NSMutableDictionary<NSString *, NSString *> *displayByIdentity =
                [requestedDisplayByIdentity mutableCopy];
            for (NSString *identity in requestedIdentities) {
                NSString *lookupError = nil;
                NSArray *matches = smartFolderTagsMatching(
                    identity, account, context, YES, &lookupError
                );
                if (!matches) {
                    failWithCode(
                        @"verification_failed",
                        lookupError ?: @"Could not query native hashtags"
                    );
                }
                if (matches.count > 1) {
                    failWithCode(
                        @"conflict",
                        [NSString stringWithFormat:
                            @"Tag #%@ is ambiguous in the note account",
                            displayByIdentity[identity]]
                    );
                }
                if (matches.count == 1) {
                    NSString *established = smartFolderTagValue(
                        matches.firstObject, @"displayText"
                    );
                    if (!established.length ||
                        ![smartFolderStandardizedTag(established)
                            isEqualToString:identity]) {
                        failWithCode(
                            @"verification_failed",
                            @"Native hashtag display metadata is inconsistent"
                        );
                    }
                    displayByIdentity[identity] = established;
                }
            }
            NSSet<NSString *> *wanted = [NSSet
                setWithArray:requestedIdentities];
            NSString *planError = nil;
            NSDictionary *plan = planHashtagRemoval(
                beforeInventory, wanted, &planError
            );
            if (!plan) {
                failWithCode(
                    @"verification_failed",
                    planError ?: @"Could not plan native hashtag removal"
                );
            }
            NSDictionary<NSString *, NSNumber *> *removedCounts =
                plan[@"removedCounts"];
            NSMutableArray<NSString *> *removedIdentities =
                [NSMutableArray array];
            NSMutableArray<NSString *> *alreadyAbsentIdentities =
                [NSMutableArray array];
            NSMutableDictionary<NSString *, NSNumber *> *publicRemovedCounts =
                [NSMutableDictionary dictionary];
            NSMutableDictionary<NSString *, NSString *> *publicTokens =
                [NSMutableDictionary dictionary];
            for (NSString *identity in requestedIdentities) {
                NSString *display = displayByIdentity[identity] ?: identity;
                NSUInteger count = [removedCounts[identity]
                    unsignedIntegerValue];
                publicRemovedCounts[display] = @(count);
                publicTokens[display] = identity;
                if (count > 0) {
                    [removedIdentities addObject:identity];
                } else {
                    [alreadyAbsentIdentities addObject:identity];
                }
            }
            BOOL changed = removedIdentities.count > 0;
            if (changed) {
                NCInstanceVoid0(note, @selector(beginEditing));
                applyHashtagRemoval(note, plan, context);
                refreshNoteHashtags(note);
                if (NCResponds(note, @selector(didChangeNoteText))) {
                    NCInstanceVoid0(note, @selector(didChangeNoteText));
                }
                NCInstanceVoid0(note, @selector(endEditing));
                if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
                    ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, NO);
                }
                stampNoteDates(note, NO);
                bumpCloudChangeCount(note, @"notesctl tags");
                saveContext(context);
                committed = YES;
            }
            injectTagTestFailures(committed, changed, noteIdentifier);
            NSDictionary *verified = verifyPersistedTagRemoval(
                noteIdentifier,
                requestedIdentities,
                displayByIdentity,
                plan[@"remainingIdentifiers"]
            );
            NSString *verificationError = [verified[@"error"]
                isKindOfClass:[NSString class]] ? verified[@"error"] : nil;
            if (verificationError.length) {
                outputTagVerificationFailure(
                    verificationError, noteIdentifier, changed
                );
            }
            NSMutableDictionary *response = [verified mutableCopy];
            response[@"status"] = changed ? @"updated" : @"ok";
            response[@"identifier"] = noteIdentifier;
            response[@"tags"] = tagDisplaysForIdentities(
                requestedIdentities, displayByIdentity
            );
            response[@"tokenIdentifiers"] = publicTokens;
            response[@"changed"] = @(changed);
            response[@"removed"] = tagDisplaysForIdentities(
                removedIdentities, displayByIdentity
            );
            response[@"alreadyAbsent"] = tagDisplaysForIdentities(
                alreadyAbsentIdentities, displayByIdentity
            );
            response[@"removedOccurrences"] = publicRemovedCounts;
            response[@"placement"] = @"preserved";
            response[@"reordered"] = @NO;
            output(response);
            return;
        }

        failWithCode(@"unknown_action", @"Unknown tag action");
    } @catch (NSException *exception) {
        if (committed) {
            outputTagVerificationFailure(
                [NSString stringWithFormat:
                    @"Native hashtag verification threw after save: %@",
                    exception.reason ?: exception.name],
                noteIdentifier,
                YES
            );
        }
        failException([NSString stringWithFormat:@"Could not %@", action], exception);
    }
}

static NSUUID *paragraphStyleUUID(id style) {
    if (!style) {
        return nil;
    }
    id uuid = NCInstance0(style, @selector(uuid));
    return [uuid isKindOfClass:[NSUUID class]] ? uuid : nil;
}

// -[ICTTParagraphStyle init] gives every style a random UUID, and a style
// saved without one keeps that random value: it changes on every load and is
// in no file. A link built from it points at nothing. Only a UUID that a
// second, independent load of the note also reports is stored in the note.
static NSSet<NSUUID *> *storedParagraphUUIDs(id note) {
    NSManagedObjectContext *second = buildManagedObjectContext(NULL, NULL);
    id reloaded = second ? resolveNote(objectIdentifier(note), second) : nil;
    NSAttributedString *content = reloaded
        ? mergeableAttributedStringContent(noteMergeableString(reloaded))
        : nil;
    if (!reloaded) {
        failWithCode(@"internal_error", @"Could not reload the note to verify its paragraph IDs");
    }
    NSMutableSet<NSUUID *> *stored = [NSMutableSet set];
    [content enumerateAttribute:kTTStyleAttribute
                        inRange:NSMakeRange(0, content.length)
                        options:0
                     usingBlock:^(id value, __unused NSRange range, __unused BOOL *stop) {
        NSUUID *uuid = paragraphStyleUUID(value);
        if (uuid) {
            [stored addObject:uuid];
        }
    }];
    return stored;
}

static id copyParagraphStyleWithUUID(id style, NSUUID *uuid) {
    id mutable = nil;
    @try {
        if ([style conformsToProtocol:@protocol(NSMutableCopying)]) {
            mutable = [style mutableCopy];
        }
    } @catch (__unused NSException *exception) {
        mutable = nil;
    }
    if (!mutable) {
        mutable = newParagraphStyle(paragraphStyleValue(style), nil);
    }
    if (mutable && uuid && NCResponds(mutable, @selector(setUuid:))) {
        NCInstanceVoid1(mutable, @selector(setUuid:), uuid);
    }
    return mutable;
}

// A paragraph's own style, read terminator-first (see
// editParagraphStyleForRange): a paragraph that starts with a tag, mention,
// or link chip has no style on its first character.
static id paragraphOwnStyle(NSAttributedString *content, NSRange paragraphRange) {
    NSRange enclosing = [content.string paragraphRangeForRange:paragraphRange];
    return editParagraphStyleForRange(content, paragraphRange, enclosing);
}

// Give one paragraph the UUID `uuid` and change nothing else. The
// paragraph's own style, with the UUID, goes on every styled run including
// the terminator, as Notes styles a paragraph; runs without a style (token
// glyphs) keep none. A paragraph with no style at all becomes Body.
static BOOL applyParagraphUUID(id mergeable, NSAttributedString *content, NSRange paragraphRange, NSUUID *uuid) {
    NSRange enclosing = [content.string paragraphRangeForRange:paragraphRange];
    id updated = copyParagraphStyleWithUUID(
        editParagraphStyleForRange(content, paragraphRange, enclosing), uuid
    );
    if (!updated) {
        return NO;
    }
    NSMutableArray<NSValue *> *styledRuns = [NSMutableArray array];
    [content enumerateAttribute:kTTStyleAttribute
                        inRange:enclosing
                        options:0
                     usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
        if (value) {
            [styledRuns addObject:[NSValue valueWithRange:range]];
        }
    }];
    if (!styledRuns.count) {
        [styledRuns addObject:[NSValue valueWithRange:enclosing]];
    }
    for (NSValue *run in styledRuns) {
        applyAttributesToMergeableString(mergeable, @{ kTTStyleAttribute: updated }, run.rangeValue);
    }
    return YES;
}

static NSString *normalizedParagraphText(NSString *text) {
    if (![text isKindOfClass:[NSString class]]) {
        return @"";
    }
    NSString *stripped = [text stringByReplacingOccurrencesOfString:@"\uFFFC" withString:@""];
    return [stripped stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
}

static BOOL tokenIdentifiesSectionLink(NSString *token);

// The UUID a whole-note link token names, in either shape Notes writes:
// applenotes://showNote?identifier=<UUID> or applenotes:note/<uuid>?ownerIdentifier=...
static NSString *noteLinkTokenTarget(NSString *token) {
    NSURLComponents *components = [NSURLComponents componentsWithString:token ?: @""];
    for (NSURLQueryItem *item in components.queryItems ?: @[]) {
        if ([item.name isEqualToString:@"identifier"] && item.value.length) {
            return item.value;
        }
    }
    NSArray<NSString *> *parts = [components.path componentsSeparatedByString:@"/"];
    NSUInteger noteIndex = [parts indexOfObject:@"note"];
    return noteIndex != NSNotFound && noteIndex + 1 < parts.count ? parts[noteIndex + 1] : nil;
}

// The text `show` displays for an inline token glyph, as notesctl/store.py
// reads it: a tag or mention's stored text, a section chip's heading text,
// and a note chip's current target title, then its stored text, then its address.
static NSString *inlineTokenDisplayText(id note, id glyphAttachment) {
    id record = inlineAttachmentForIdentifier(note, attachmentIdentifierFromTTAttachment(glyphAttachment));
    NSString *alt = nil;
    NSString *token = nil;
    @try { alt = [record valueForKey:@"altText"]; } @catch (__unused NSException *e) {}
    @try { token = [record valueForKey:@"tokenContentIdentifier"]; } @catch (__unused NSException *e) {}
    alt = [alt isKindOfClass:[NSString class]]
        ? [alt stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
        : @"";
    token = [token isKindOfClass:[NSString class]] ? token : @"";
    if (![attachmentUTIFromTTAttachment(glyphAttachment) isEqualToString:kLinkInlineUTI] ||
        !token.length || tokenIdentifiesSectionLink(token)) {
        return alt;
    }
    NSString *targetUUID = noteLinkTokenTarget(token);
    id context = [note respondsToSelector:@selector(managedObjectContext)] ? [note managedObjectContext] : nil;
    // Notes stores identifiers in upper case, but its link editor writes the
    // target in lower case, so try the token's spelling and both cases.
    id target = targetUUID.length && context
        ? (resolveNote(targetUUID, context)
            ?: resolveNote([targetUUID uppercaseString], context)
            ?: resolveNote([targetUUID lowercaseString], context))
        : nil;
    NSString *title = nil;
    if (target && !objectMarkedForDeletion(target)) {
        @try { title = [target valueForKey:@"title"]; } @catch (__unused NSException *e) {}
    }
    title = [title isKindOfClass:[NSString class]]
        ? [title stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]]
        : @"";
    return title.length ? title : (alt.length ? alt : token);
}

// One paragraph as `show` displays it: each inline token glyph becomes its
// display text; any other attachment glyph is dropped, as normalizedParagraphText does.
static NSString *displayedParagraphText(id note, NSAttributedString *content, NSRange paragraphRange) {
    NSString *string = content.string;
    NSMutableString *text = [NSMutableString string];
    __block NSUInteger cursor = paragraphRange.location;
    [content enumerateAttribute:@"NSAttachment"
                        inRange:paragraphRange
                        options:0
                     usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
        if (!value) {
            return;
        }
        for (NSUInteger index = range.location; index < NSMaxRange(range); index++) {
            if ([string characterAtIndex:index] != 0xFFFC) {
                continue;
            }
            [text appendString:[string substringWithRange:NSMakeRange(cursor, index - cursor)]];
            if (guardedUTIIsInlineToken(attachmentUTIFromTTAttachment(value))) {
                [text appendString:inlineTokenDisplayText(note, value)];
            }
            cursor = index + 1;
        }
    }];
    [text appendString:[string substringWithRange:NSMakeRange(cursor, NSMaxRange(paragraphRange) - cursor)]];
    return normalizedParagraphText(text);
}

// afterMatch names a paragraph by its visible text: with attachment glyphs
// removed, or exactly as `show` displays it, chip titles and #tags included.
static void insertAttributedStringAfterMatchingParagraph(id note, NSAttributedString *insertion, NSString *match) {
    if (!note || !insertion.length || !match.length) {
        failWithCode(@"invalid_request", @"note, insertion, and afterMatch are required");
    }
    id mergeable = noteMergeableString(note);
    if (![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
        failWithCode(@"internal_error", @"Note text storage is not editable in this process");
    }
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    NSString *wanted = normalizedParagraphText(match);
    __block NSRange found = NSMakeRange(NSNotFound, 0);
    __block NSUInteger matches = 0;
    [content.string enumerateSubstringsInRange:NSMakeRange(0, content.length)
                                       options:NSStringEnumerationByParagraphs
                                    usingBlock:^(NSString *substring, NSRange paragraphRange, __unused NSRange enclosingRange, __unused BOOL *stop) {
        BOOL holdsGlyph = [substring rangeOfString:@"\uFFFC"].location != NSNotFound;
        if ([normalizedParagraphText(substring) isEqualToString:wanted] ||
            (holdsGlyph && [displayedParagraphText(note, content, paragraphRange) isEqualToString:wanted])) {
            found = paragraphRange;
            matches += 1;
        }
    }];
    if (matches == 0) {
        failWithCode(@"paragraph_not_found", @"No visible paragraph exactly matches afterMatch");
    }
    if (matches > 1) {
        failWithCode(@"ambiguous_paragraph", @"More than one visible paragraph exactly matches afterMatch");
    }

    NSMutableAttributedString *styledInsertion = [insertion mutableCopy];
    if (found.length && found.location < content.length) {
        id style = [content attribute:kTTStyleAttribute atIndex:found.location effectiveRange:NULL];
        if (style) {
            [styledInsertion addAttribute:kTTStyleAttribute value:style range:NSMakeRange(0, styledInsertion.length)];
        }
    }
    NCInstanceVoid0(note, @selector(beginEditing));
    ((void (*)(id, SEL, NSRange, id))objc_msgSend)(
        mergeable,
        @selector(replaceCharactersInRange:withAttributedString:),
        NSMakeRange(NSMaxRange(found), 0),
        styledInsertion
    );
    if (NCResponds(note, @selector(didChangeNoteText))) {
        NCInstanceVoid0(note, @selector(didChangeNoteText));
    }
    NCInstanceVoid0(note, @selector(endEditing));
}

// Sections are Heading and Subheading paragraphs. The Title line names the
// note itself, so a section link never targets it.
static BOOL headingStyleValue(NSUInteger styleValue) {
    return styleValue == kTTStyleHeading || styleValue == kTTStyleSubheading;
}

// Paragraph indexes intentionally cover non-empty visible paragraphs only.
// Empty lines are poor anchors and NSString's paragraph enumeration can treat
// trailing empty ranges differently across OS releases.
static NSArray<NSDictionary *> *paragraphRecords(NSAttributedString *content, NSSet<NSUUID *> *storedUUIDs) {
    if (!content.length) {
        return @[];
    }
    NSMutableArray<NSDictionary *> *records = [NSMutableArray array];
    __block NSUInteger paragraphIndex = 0;
    [content.string enumerateSubstringsInRange:NSMakeRange(0, content.length)
                                       options:NSStringEnumerationByParagraphs
                                    usingBlock:^(NSString *substring, NSRange paragraphRange, __unused NSRange enclosingRange, __unused BOOL *stop) {
        if (paragraphRange.length == 0) {
            return;
        }
        NSString *text = normalizedParagraphText(substring);
        if (!text.length) {
            return;
        }
        id style = paragraphOwnStyle(content, paragraphRange);
        NSUUID *paragraphUUID = paragraphStyleUUID(style);
        NSMutableDictionary *record = [NSMutableDictionary dictionaryWithDictionary:@{
            @"index": @(paragraphIndex),
            @"text": text,
            @"style": @(paragraphStyleValue(style)),
        }];
        if (paragraphUUID && [storedUUIDs containsObject:paragraphUUID]) {
            record[@"paragraphId"] = [[[paragraphUUID UUIDString] uppercaseString] copy];
        }
        [records addObject:record];
        paragraphIndex += 1;
    }];
    return records;
}

static NSRange paragraphRangeForVisibleIndex(NSAttributedString *content, NSUInteger wantedIndex, NSString **textOut) {
    if (!content.length) {
        return NSMakeRange(NSNotFound, 0);
    }
    __block NSUInteger paragraphIndex = 0;
    __block NSRange found = NSMakeRange(NSNotFound, 0);
    __block NSString *foundText = nil;
    [content.string enumerateSubstringsInRange:NSMakeRange(0, content.length)
                                       options:NSStringEnumerationByParagraphs
                                    usingBlock:^(NSString *substring, NSRange paragraphRange, __unused NSRange enclosingRange, BOOL *stop) {
        if (paragraphRange.length == 0) {
            return;
        }
        NSString *text = normalizedParagraphText(substring);
        if (!text.length) {
            return;
        }
        if (paragraphIndex == wantedIndex) {
            found = paragraphRange;
            foundText = text;
            *stop = YES;
            return;
        }
        paragraphIndex += 1;
    }];
    if (textOut) {
        *textOut = foundText;
    }
    return found;
}

static void handleListParagraphs(NSDictionary *cmd, id context) {
    NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
    if (![moc isKindOfClass:[NSManagedObjectContext class]]) {
        failWithCode(@"context_unavailable", @"list_paragraphs requires a Core Data context");
    }
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]] ? cmd[@"identifier"] : nil;
    if (!identifier.length) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    id note = resolveNote(identifier, moc);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    output(@{
        @"status": @"ok",
        @"identifier": [objectIdentifier(note) uppercaseString] ?: @"",
        @"paragraphs": paragraphRecords(content, storedParagraphUUIDs(note)),
    });
}

static void handleSetParagraphUUID(NSDictionary *cmd, id context) {
    NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
    if (![moc isKindOfClass:[NSManagedObjectContext class]]) {
        failWithCode(@"context_unavailable", @"set_paragraph_uuid requires a Core Data context");
    }
    NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]] ? cmd[@"identifier"] : nil;
    NSNumber *indexValue = [cmd[@"paragraphIndex"] isKindOfClass:[NSNumber class]] ? cmd[@"paragraphIndex"] : nil;
    NSString *expectedText = [cmd[@"expectedText"] isKindOfClass:[NSString class]] ? cmd[@"expectedText"] : nil;
    NSString *requestedUUID = [cmd[@"paragraphId"] isKindOfClass:[NSString class]] ? cmd[@"paragraphId"] : nil;
    if (!identifier.length || !indexValue || indexValue.longLongValue < 0 || !expectedText.length) {
        failWithCode(@"invalid_request", @"identifier, non-negative paragraphIndex, and expectedText are required");
    }
    NSUUID *paragraphUUID = requestedUUID.length ? [[NSUUID alloc] initWithUUIDString:requestedUUID] : [NSUUID UUID];
    if (!paragraphUUID) {
        failWithCode(@"invalid_request", @"paragraphId is not a valid UUID");
    }

    id note = resolveNote(identifier, moc);
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    requireWritableNoteBody(note);
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    NSString *actualText = nil;
    NSRange paragraphRange = paragraphRangeForVisibleIndex(content, indexValue.unsignedIntegerValue, &actualText);
    if (paragraphRange.location == NSNotFound) {
        failWithCode(@"invalid_request", @"paragraphIndex no longer exists");
    }
    if (![normalizedParagraphText(expectedText) isEqualToString:actualText]) {
        failWithCode(@"paragraph_changed", @"paragraph text changed before its UUID could be assigned");
    }

    id oldStyle = paragraphOwnStyle(content, paragraphRange);
    NSUUID *oldUUID = paragraphStyleUUID(oldStyle);
    if (oldUUID && ![storedParagraphUUIDs(note) containsObject:oldUUID]) {
        oldUUID = nil;
    }
    NSString *newUUIDString = [[[paragraphUUID UUIDString] uppercaseString] copy];
    if (oldUUID && [oldUUID isEqual:paragraphUUID]) {
        output(@{
            @"status": @"ok",
            @"identifier": [objectIdentifier(note) uppercaseString] ?: @"",
            @"paragraphIndex": indexValue,
            @"paragraphId": newUUIDString,
            @"text": actualText ?: @"",
            @"style": @(paragraphStyleValue(oldStyle)),
            @"changed": @NO,
        });
        return;
    }

    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        if (!applyParagraphUUID(mergeable, content, paragraphRange, paragraphUUID)) {
            failWithCode(@"internal_error", @"Could not build paragraph style with a UUID");
        }
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(note, @"notesctl paragraph anchor");
        stampNoteDates(note, NO);
        regenerateAndSaveNote(note, moc);
    } @catch (NSException *exception) {
        failException(@"Could not assign paragraph UUID", exception);
    }

    // The save above has committed, so a failed check here must say so.
    NSMutableAttributedString *verifiedContent = mergeableAttributedStringContent(noteMergeableString(note));
    NSString *verifiedText = nil;
    NSRange verifiedRange = paragraphRangeForVisibleIndex(verifiedContent, indexValue.unsignedIntegerValue, &verifiedText);
    id verifiedStyle = verifiedRange.location == NSNotFound
        ? nil
        : paragraphOwnStyle(verifiedContent, verifiedRange);
    NSUUID *verifiedUUID = paragraphStyleUUID(verifiedStyle);
    if (!verifiedUUID || ![verifiedUUID isEqual:paragraphUUID]) {
        output(@{
            @"status": @"error",
            @"code": @"verification_failed",
            @"message": verifiedRange.location == NSNotFound
                ? @"paragraph disappeared after UUID assignment"
                : @"paragraph UUID did not persist",
            @"identifier": [objectIdentifier(note) uppercaseString] ?: @"",
            @"committed": @YES,
            @"indeterminate": @YES,
        });
        exit(1);
    }
    output(@{
        @"status": @"updated",
        @"identifier": [objectIdentifier(note) uppercaseString] ?: @"",
        @"paragraphIndex": indexValue,
        @"paragraphId": newUUIDString,
        @"previousParagraphId": oldUUID ? [[oldUUID UUIDString] uppercaseString] : [NSNull null],
        @"text": verifiedText ?: @"",
        @"style": @(paragraphStyleValue(verifiedStyle)),
        @"changed": @YES,
    });
}

// Find the target paragraph in `content`. Returns {NSNotFound,0} when no match.
// A paragraph ID names any paragraph. A heading names one Heading or
// Subheading: the one whose text equals it, ignoring case, else the one that
// contains it; several candidates are refused. With neither, the first
// Heading or Subheading is used. Styles are read terminator-first, so a
// heading that starts with a chip still counts.
static NSRange findSectionParagraphRange(NSAttributedString *content, NSString *heading, NSString *paragraphId, NSString **sectionNameOut) {
    if (!content.length) {
        return NSMakeRange(NSNotFound, 0);
    }
    NSString *wantHeading = nil;
    if (heading) {
        wantHeading = [[heading stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] lowercaseString];
        if (!wantHeading.length && !paragraphId.length) {
            failWithCode(@"invalid_request", @"heading must not be empty; omit it for the first heading");
        }
    }
    NSUUID *wantUUID = nil;
    if (paragraphId.length) {
        wantUUID = [[NSUUID alloc] initWithUUIDString:paragraphId];
        if (!wantUUID) {
            failWithCode(@"invalid_request", @"paragraphId is not a valid UUID");
        }
    }

    __block NSRange foundRange = NSMakeRange(NSNotFound, 0);
    __block NSString *foundName = @"";
    NSMutableArray<NSDictionary *> *exact = [NSMutableArray array];
    NSMutableArray<NSDictionary *> *containing = [NSMutableArray array];
    [content.string enumerateSubstringsInRange:NSMakeRange(0, content.length)
                                       options:NSStringEnumerationByParagraphs
                                    usingBlock:^(NSString *substring, NSRange paragraphRange, NSRange enclosingRange, BOOL *stop) {
        if (paragraphRange.length == 0) {
            return;
        }
        id paragraphStyle = editParagraphStyleForRange(content, paragraphRange, enclosingRange);
        NSUInteger styleValue = paragraphStyleValue(paragraphStyle);
        NSString *paraText = normalizedParagraphText(substring);

        if (wantUUID) {
            NSUUID *paraUUID = paragraphStyleUUID(paragraphStyle);
            if (paraUUID && [paraUUID isEqual:wantUUID]) {
                foundRange = paragraphRange;
                foundName = paraText;
                *stop = YES;
            }
            return;
        }
        if (!headingStyleValue(styleValue) || !paraText.length) {
            return;
        }
        if (!wantHeading.length) {
            foundRange = paragraphRange;
            foundName = paraText;
            *stop = YES;
            return;
        }
        NSDictionary *candidate = @{ @"range": [NSValue valueWithRange:paragraphRange], @"name": paraText };
        NSString *folded = [paraText lowercaseString];
        if ([folded isEqualToString:wantHeading]) {
            [exact addObject:candidate];
        } else if ([folded rangeOfString:wantHeading].location != NSNotFound) {
            [containing addObject:candidate];
        }
    }];

    if (!wantUUID && wantHeading.length) {
        NSArray<NSDictionary *> *matches = exact.count ? exact : containing;
        if (matches.count > 1) {
            failWithCode(
                @"ambiguous_paragraph",
                [NSString stringWithFormat:
                    @"heading '%@' matches %lu headings; use the exact heading text or a paragraph ID",
                    heading, (unsigned long)matches.count]
            );
        }
        if (matches.count == 1) {
            foundRange = [matches.firstObject[@"range"] rangeValue];
            foundName = matches.firstObject[@"name"];
        }
    }

    if (foundRange.location == NSNotFound) {
        return NSMakeRange(NSNotFound, 0);
    }
    if (sectionNameOut) {
        *sectionNameOut = foundName ?: @"";
    }
    return foundRange;
}

static NSAttributedString *inlineLinkGlyphAttributedString(NSString *inlineId) {
    if (!inlineId.length) {
        return nil;
    }
    Class ttClass = NCClass(@"ICTTAttachment");
    if (!ttClass) {
        return nil;
    }
    id tt = ((id (*)(id, SEL))objc_msgSend)([ttClass alloc], @selector(init));
    if (NCResponds(tt, @selector(setAttachmentIdentifier:))) {
        NCInstanceVoid1(tt, @selector(setAttachmentIdentifier:), inlineId);
    }
    if (NCResponds(tt, @selector(setAttachmentUTI:))) {
        NCInstanceVoid1(tt, @selector(setAttachmentUTI:), kLinkInlineUTI);
    }
    NSMutableDictionary *attrs = [NSMutableDictionary dictionary];
    attrs[@"NSAttachment"] = tt;
    id style = newParagraphStyle(kTTStyleBody, nil);
    if (style) {
        attrs[kTTStyleAttribute] = style;
    }
    attrs[@"TTTimestamp"] = @((NSInteger)[[NSDate date] timeIntervalSince1970]);
    return [[NSAttributedString alloc] initWithString:@"\uFFFC" attributes:attrs];
}

static NSString *attachmentIdentifierFromTTAttachment(id attachment) {
    if (!attachment) {
        return nil;
    }
    @try {
        NSString *value = NCInstance0(attachment, @selector(attachmentIdentifier));
        if ([value isKindOfClass:[NSString class]] && value.length) {
            return value;
        }
    } @catch (__unused NSException *exception) {}
    @try {
        NSString *value = [attachment valueForKey:@"attachmentIdentifier"];
        if ([value isKindOfClass:[NSString class]] && value.length) {
            return value;
        }
    } @catch (__unused NSException *exception) {}
    return nil;
}

static NSString *attachmentUTIFromTTAttachment(id attachment) {
    if (!attachment) {
        return nil;
    }
    @try {
        NSString *value = NCInstance0(attachment, @selector(attachmentUTI));
        if ([value isKindOfClass:[NSString class]] && value.length) {
            return value;
        }
    } @catch (__unused NSException *exception) {}
    @try {
        NSString *value = [attachment valueForKey:@"attachmentUTI"];
        if ([value isKindOfClass:[NSString class]] && value.length) {
            return value;
        }
    } @catch (__unused NSException *exception) {}
    return nil;
}

static id inlineAttachmentForIdentifier(id note, NSString *inlineId) {
    if (!inlineId.length) {
        return nil;
    }
    id inlineSet = nil;
    @try { inlineSet = [note valueForKey:@"inlineAttachments"]; } @catch (__unused NSException *e) {}
    NSArray *inlines = [inlineSet respondsToSelector:@selector(allObjects)] ? [inlineSet allObjects] : nil;
    for (id att in inlines) {
        @try {
            NSString *identifier = [att valueForKey:@"identifier"];
            if ([identifier isEqualToString:inlineId]) {
                return att;
            }
        } @catch (__unused NSException *e) {}
    }
    return nil;
}

static BOOL tokenIdentifiesSectionLink(NSString *token) {
    if (![token isKindOfClass:[NSString class]] || token.length == 0 ||
        ![[token lowercaseString] hasPrefix:@"applenotes:"]) {
        return NO;
    }
    NSURLComponents *components = [NSURLComponents componentsWithString:token];
    for (NSURLQueryItem *item in components.queryItems ?: @[]) {
        if ([item.name isEqualToString:@"paragraphID"] &&
            [[NSUUID alloc] initWithUUIDString:item.value ?: @""] != nil) {
            return YES;
        }
    }
    return NO;
}

static BOOL inlineAttachmentIsSectionLink(id note, NSString *inlineId) {
    id inlineAttachment = inlineAttachmentForIdentifier(note, inlineId);
    if (!inlineAttachment) {
        return NO;
    }
    NSString *token = nil;
    @try { token = [inlineAttachment valueForKey:@"tokenContentIdentifier"]; } @catch (__unused NSException *e) {}
    return tokenIdentifiesSectionLink(token);
}

static void markInlineAttachmentDeleted(id note, NSString *inlineId, NSManagedObjectContext *moc) {
    id att = inlineAttachmentForIdentifier(note, inlineId);
    if (!att) {
        return;
    }
    @try {
        if ([att respondsToSelector:@selector(markForDeletion)]) {
            ((void (*)(id, SEL))objc_msgSend)(att, @selector(markForDeletion));
        } else {
            [moc deleteObject:att];
        }
    } @catch (__unused NSException *e) {}
}

static NSArray<NSDictionary *> *sectionLinkGlyphRanges(NSAttributedString *content, id note) {
    NSMutableArray<NSDictionary *> *ranges = [NSMutableArray array];
    [content enumerateAttributesInRange:NSMakeRange(0, content.length) options:0 usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attrs, NSRange range, __unused BOOL *stop) {
        id attachment = attrs[@"NSAttachment"];
        NSString *uti = attachmentUTIFromTTAttachment(attachment);
        if ([uti isEqualToString:kLinkInlineUTI]) {
            NSString *inlineId = attachmentIdentifierFromTTAttachment(attachment) ?: @"";
            // Ordinary note-link chips use the same UTI. Only a backing inline
            // attachment with a valid paragraphID token is a section link.
            if (!inlineAttachmentIsSectionLink(note, inlineId)) {
                return;
            }
            NSUInteger start = range.location;
            NSUInteger length = range.length;
            NSString *text = content.string ?: @"";
            BOOL beginsLine = range.location == 0 || [text characterAtIndex:range.location - 1] == '\n';
            BOOL endsLine = NSMaxRange(range) == text.length || [text characterAtIndex:NSMaxRange(range)] == '\n';
            // Consume a separator only when the glyph is the whole line. This
            // preserves surrounding prose if a native chip ever appears inline.
            if (beginsLine && endsLine) {
                if (NSMaxRange(range) < text.length) {
                    length += 1;
                } else if (range.location > 0) {
                    start -= 1;
                    length += 1;
                }
            }
            [ranges addObject:@{ @"range": [NSValue valueWithRange:NSMakeRange(start, length)], @"inlineId": inlineId }];
        }
    }];
    return ranges;
}

static NSArray<NSValue *> *mergedSectionLinkDeletionRanges(NSArray<NSDictionary *> *entries) {
    NSMutableArray<NSValue *> *merged = [NSMutableArray array];
    for (NSDictionary *entry in entries) {
        NSRange next = [entry[@"range"] rangeValue];
        if (next.location == NSNotFound || next.length == 0) {
            continue;
        }
        NSValue *lastValue = merged.lastObject;
        if (!lastValue) {
            [merged addObject:[NSValue valueWithRange:next]];
            continue;
        }
        NSRange last = lastValue.rangeValue;
        if (next.location <= NSMaxRange(last)) {
            NSUInteger end = MAX(NSMaxRange(last), NSMaxRange(next));
            merged[merged.count - 1] = [NSValue valueWithRange:NSMakeRange(last.location, end - last.location)];
        } else {
            [merged addObject:[NSValue valueWithRange:next]];
        }
    }
    return merged;
}

static NSUInteger indexAfterTitleLine(NSAttributedString *content) {
    NSString *text = content.string ?: @"";
    NSRange nl = [text rangeOfString:@"\n"];
    return (nl.location == NSNotFound) ? text.length : nl.location + 1;
}

static BOOL isSectionLinkGlyphAtIndex(NSAttributedString *content, NSUInteger index, id note) {
    if (index >= content.length) {
        return NO;
    }
    NSDictionary *attrs = [content attributesAtIndex:index effectiveRange:NULL];
    id attachment = attrs[@"NSAttachment"];
    if (![attachmentUTIFromTTAttachment(attachment) isEqualToString:kLinkInlineUTI]) {
        return NO;
    }
    return inlineAttachmentIsSectionLink(note, attachmentIdentifierFromTTAttachment(attachment));
}

static NSUInteger indexAfterTitleAndLeadingSectionLinks(NSAttributedString *content, id note) {
    NSString *text = content.string ?: @"";
    NSUInteger index = indexAfterTitleLine(content);
    while (index < text.length && isSectionLinkGlyphAtIndex(content, index, note)) {
        index += 1;
        if (index < text.length && [text characterAtIndex:index] == '\n') {
            index += 1;
        }
    }
    return index;
}

static void insertAttributedStringInNote(id note, NSAttributedString *insertion, NSString *position, BOOL clearExistingSectionLinks, NSManagedObjectContext *moc) {
    if (!note || !insertion.length) {
        return;
    }
    id mergeable = noteMergeableString(note);
    if (![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
        failWithCode(@"internal_error", @"Note text storage is not editable in this process");
    }
    NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
    if (!content) {
        failWithCode(@"internal_error", @"Could not read note text storage");
    }

    NSString *effectivePosition = position.length ? position : @"end";
    if (![effectivePosition isEqualToString:@"end"] && ![effectivePosition isEqualToString:@"belowTitle"]) {
        failWithCode(@"invalid_request", @"position must be end or belowTitle");
    }

    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        if (clearExistingSectionLinks) {
            NSArray<NSDictionary *> *entries = sectionLinkGlyphRanges(content, note);
            for (NSDictionary *entry in entries) {
                NSString *inlineId = [entry[@"inlineId"] isKindOfClass:[NSString class]] ? entry[@"inlineId"] : nil;
                markInlineAttachmentDeleted(note, inlineId, moc);
            }
            NSArray<NSValue *> *ranges = mergedSectionLinkDeletionRanges(entries);
            for (NSValue *rangeValue in [ranges reverseObjectEnumerator]) {
                NSRange range = rangeValue.rangeValue;
                if (NSMaxRange(range) <= content.length) {
                    NCInstanceVoidReplaceRange(mergeable, @selector(replaceCharactersInRange:withAttributedString:), range, [[NSAttributedString alloc] initWithString:@""]);
                    [content deleteCharactersInRange:range];
                }
            }
        }

        NSMutableAttributedString *payload = [[NSMutableAttributedString alloc] init];
        NSUInteger insertIndex = 0;
        if ([effectivePosition isEqualToString:@"belowTitle"]) {
            insertIndex = indexAfterTitleAndLeadingSectionLinks(content, note);
        }
        if ([effectivePosition isEqualToString:@"belowTitle"] && insertIndex < content.length) {
            // The chip gets its own line, closed with the chip's own style.
            id chipStyle = [insertion attribute:kTTStyleAttribute
                                        atIndex:insertion.length - 1
                                 effectiveRange:NULL];
            [payload appendAttributedString:insertion];
            [payload appendAttributedString:[[NSAttributedString alloc]
                initWithString:@"\n"
                    attributes:chipStyle ? @{ kTTStyleAttribute: chipStyle } : @{}]];
        } else {
            // At the end, including below a title (or chip line) that
            // nothing follows: close the open last paragraph first, or the
            // chip would join the title line.
            insertIndex = content.length;
            [payload appendAttributedString:paragraphBreakClosingBody(content)];
            [payload appendAttributedString:insertion];
        }

        NCInstanceVoidReplaceRange(mergeable, @selector(replaceCharactersInRange:withAttributedString:), NSMakeRange(insertIndex, 0), payload);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
    } @catch (NSException *exception) {
        failException(@"Could not insert section link", exception);
    }
}

static void insertAttributedStringAtEndOfNote(id note, NSAttributedString *insertion) {
    if (!note || !insertion.length) {
        return;
    }
    id mergeable = noteMergeableString(note);
    if (![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
        failWithCode(@"internal_error", @"Note text storage is not editable in this process");
    }
    id rawString = ((id (*)(id, SEL))objc_msgSend)(mergeable, @selector(string));
    NSUInteger len = [rawString respondsToSelector:@selector(length)] ? [rawString length] : 0;
    NSAttributedString *existing = mergeableAttributedStringContent(mergeable);
    NSMutableAttributedString *payload = [[NSMutableAttributedString alloc] init];
    if (existing.length == len) {
        [payload appendAttributedString:paragraphBreakClosingBody(existing)];
    } else if (len > 0) {
        [payload appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
    }
    [payload appendAttributedString:insertion];
    NCInstanceVoid0(note, @selector(beginEditing));
    ((void (*)(id, SEL, NSRange, id))objc_msgSend)(mergeable, @selector(replaceCharactersInRange:withAttributedString:), NSMakeRange(len, 0), payload);
    if (NCResponds(note, @selector(didChangeNoteText))) {
        NCInstanceVoid0(note, @selector(didChangeNoteText));
    }
    NCInstanceVoid0(note, @selector(endEditing));
}

static id createInlineLinkAttachment(id note, NSString *inlineId, NSString *altText, NSString *token, id context) {
    NSManagedObjectContext *moc = [context isKindOfClass:[NSManagedObjectContext class]] ? (NSManagedObjectContext *)context : nil;
    if (!moc) {
        @try {
            moc = [(NSManagedObject *)note managedObjectContext];
        } @catch (__unused NSException *exception) {
        }
    }
    if (!moc) {
        return nil;
    }
    NSString *inlineID = inlineId.length ? inlineId : [[NSUUID UUID] UUIDString];
    inlineID = [inlineID uppercaseString];
    id inlineAttachment = [NSEntityDescription insertNewObjectForEntityForName:@"ICInlineAttachment" inManagedObjectContext:moc];
    NSDate *now = [NSDate date];
    @try {
        [inlineAttachment setValue:inlineID forKey:@"identifier"];
        [inlineAttachment setValue:kLinkInlineUTI forKey:@"typeUTI"];
        [inlineAttachment setValue:altText forKey:@"altText"];
        [inlineAttachment setValue:token forKey:@"tokenContentIdentifier"];
        [inlineAttachment setValue:note forKey:@"note"];
        id account = noteAccount(note);
        if (account) {
            [inlineAttachment setValue:account forKey:@"account"];
        }
        NSEntityDescription *entity = [(NSManagedObject *)inlineAttachment entity];
        if (entity.attributesByName[@"creationDate"]) {
            [inlineAttachment setValue:now forKey:@"creationDate"];
        }
        if (entity.attributesByName[@"modificationDate"]) {
            [inlineAttachment setValue:now forKey:@"modificationDate"];
        }
        if (entity.attributesByName[@"markedForDeletion"]) {
            [inlineAttachment setValue:@NO forKey:@"markedForDeletion"];
        }
    } @catch (NSException *exception) {
        failException(@"Could not create inline link attachment", exception);
    }
    if (NCResponds(note, @selector(addInlineAttachmentsObject:))) {
        NCInstanceVoid1(note, @selector(addInlineAttachmentsObject:), inlineAttachment);
    } else if (NCResponds(note, @selector(addInlineAttachmentWithIdentifier:))) {
        NCInstanceVoid1(note, @selector(addInlineAttachmentWithIdentifier:), inlineID);
    }
    bumpCloudChangeCount(inlineAttachment, @"notesctl section link");
    return inlineAttachment;
}

static void handleAddSectionLink(NSDictionary *cmd, id context) {
    NSManagedObjectContext *moc = (NSManagedObjectContext *)context;
    if (![moc isKindOfClass:[NSManagedObjectContext class]]) {
        failWithCode(@"context_unavailable", @"add_section_link requires a Core Data context");
    }

    NSString *sourceIdentifier = cmd[@"identifier"];
    if (![sourceIdentifier isKindOfClass:[NSString class]] || sourceIdentifier.length == 0) {
        failWithCode(@"invalid_request", @"identifier is required");
    }
    NSString *targetIdentifier = [cmd[@"target"] isKindOfClass:[NSString class]] ? cmd[@"target"] : sourceIdentifier;
    NSString *heading = [cmd[@"heading"] isKindOfClass:[NSString class]] ? cmd[@"heading"] : nil;
    NSString *paragraphId = [cmd[@"paragraphId"] isKindOfClass:[NSString class]] ? cmd[@"paragraphId"] : nil;
    NSString *position = [cmd[@"position"] isKindOfClass:[NSString class]] ? cmd[@"position"] : @"end";
    id clearExistingValue = cmd[@"clearExistingSectionLinks"];
    if (clearExistingValue != nil && !NCIsJSONBoolean(clearExistingValue)) {
        failWithCode(
            @"invalid_request",
            @"clearExistingSectionLinks must be a boolean"
        );
    }
    BOOL clearExistingSectionLinks = [clearExistingValue boolValue];
    if (!heading.length && !paragraphId.length && cmd[@"heading"] == [NSNull null]) {
        heading = nil; // explicit null => first heading in target
    }

    id sourceNote = resolveNote(sourceIdentifier, moc);
    if (!sourceNote) {
        failWithCode(@"invalid_request", @"Source note not found");
    }
    requireWritableNoteBody(sourceNote);
    id targetNote = resolveNote(targetIdentifier, moc);
    if (!targetNote) {
        failWithCode(@"invalid_request", @"Target note not found");
    }

    id targetMergeable = noteMergeableString(targetNote);
    NSMutableAttributedString *targetContent = mergeableAttributedStringContent(targetMergeable);
    if (!targetContent.length) {
        failWithCode(@"invalid_request", @"target note has no text to link to");
    }

    NSString *sectionName = @"";
    NSRange paragraphRange = findSectionParagraphRange(targetContent, heading, paragraphId, &sectionName);
    if (paragraphRange.location == NSNotFound) {
        if (paragraphId.length) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"no paragraph with id %@ in target note", paragraphId]);
        }
        if (heading.length) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"heading '%@' not found in target note", heading]);
        }
        failWithCode(@"invalid_request", @"no heading found in target note");
    }

    id existingStyle = paragraphOwnStyle(targetContent, paragraphRange);
    NSUUID *paraUUID = paragraphStyleUUID(existingStyle);
    if (paraUUID && ![storedParagraphUUIDs(targetNote) containsObject:paraUUID]) {
        paraUUID = nil;
    }
    BOOL minted = NO;
    if (!paraUUID) {
        // Minting writes the UUID into the target's body, so the target must
        // pass the same checks as the source.
        requireWritableNoteBody(targetNote);
        paraUUID = [NSUUID UUID];
        minted = YES;
    }

    NSString *targetUUID = [objectIdentifier(targetNote) uppercaseString];
    NSString *paraUUIDString = [[paraUUID UUIDString] uppercaseString];
    NSString *token = [NSString stringWithFormat:@"applenotes://showNote?identifier=%@&paragraphID=%@", targetUUID, paraUUIDString];
    if (!sectionName.length) {
        sectionName = normalizedParagraphText([[targetContent string] substringWithRange:paragraphRange]);
    }

    NSMutableArray<NSString *> *warnings = [NSMutableArray array];
    NSString *inlineId = [[[NSUUID UUID] UUIDString] uppercaseString];

    @try {
        if (minted) {
            NCInstanceVoid0(targetNote, @selector(beginEditing));
            if (!applyParagraphUUID(targetMergeable, targetContent, paragraphRange, paraUUID)) {
                failWithCode(@"internal_error", @"Could not build paragraph style with section UUID");
            }
            if (NCResponds(targetNote, @selector(didChangeNoteText))) {
                NCInstanceVoid0(targetNote, @selector(didChangeNoteText));
            }
            NCInstanceVoid0(targetNote, @selector(endEditing));
            bumpCloudChangeCount(targetNote, @"notesctl section uuid");
            stampNoteDates(targetNote, NO);
        }

        id inlineAttachment = createInlineLinkAttachment(sourceNote, inlineId, sectionName, token, moc);
        if (!inlineAttachment) {
            failWithCode(@"internal_error", @"Could not create inline link attachment");
        }

        NSAttributedString *glyph = inlineLinkGlyphAttributedString(inlineId);
        if (!glyph) {
            failWithCode(@"internal_error", @"Could not build inline link glyph");
        }
        if ([position isEqualToString:@"end"] && !clearExistingSectionLinks) {
            insertAttributedStringAtEndOfNote(sourceNote, glyph);
        } else {
            insertAttributedStringInNote(sourceNote, glyph, position, clearExistingSectionLinks, moc);
        }
        bumpCloudChangeCount(sourceNote, @"notesctl section link");
        stampNoteDates(sourceNote, NO);
        regenerateAndSaveNote(sourceNote, moc);
    } @catch (NSException *exception) {
        failException(@"Could not add section link", exception);
    }

    NSMutableDictionary *resp = [NSMutableDictionary dictionaryWithDictionary:@{
        @"status": @"updated",
        @"identifier": objectIdentifier(sourceNote) ?: @"",
        @"target": targetUUID,
        @"section": sectionName ?: @"",
        @"paragraphId": paraUUIDString,
        @"token": token,
        @"uuidMinted": @(minted),
    }];
    if (warnings.count) {
        resp[@"warnings"] = warnings;
    }
    output(resp);
}

#pragma mark - compose_note

// Parse a #RRGGBB (or #RGB) string into an sRGB NSColor. Returns nil on bad input.
static NSColor *colorFromHexString(NSString *hex) {
    if (![hex isKindOfClass:[NSString class]]) {
        return nil;
    }
    NSString *s = [hex stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
    if ([s hasPrefix:@"#"]) {
        s = [s substringFromIndex:1];
    }
    if (s.length == 3) {
        unichar r = [s characterAtIndex:0], g = [s characterAtIndex:1], b = [s characterAtIndex:2];
        s = [NSString stringWithFormat:@"%C%C%C%C%C%C", r, r, g, g, b, b];
    }
    // scanHexInt: stops at the first non-hex character (and skips a "0x" or
    // leading spaces) yet still succeeds, so check every digit first.
    NSCharacterSet *nonHex = [[NSCharacterSet
        characterSetWithCharactersInString:@"0123456789abcdefABCDEF"] invertedSet];
    if (s.length != 6 || [s rangeOfCharacterFromSet:nonHex].location != NSNotFound) {
        return nil;
    }
    unsigned int value = 0;
    NSScanner *scanner = [NSScanner scannerWithString:s];
    if (![scanner scanHexInt:&value]) {
        return nil;
    }
    CGFloat rr = ((value >> 16) & 0xFF) / 255.0;
    CGFloat gg = ((value >> 8) & 0xFF) / 255.0;
    CGFloat bb = (value & 0xFF) / 255.0;
    return [NSColor colorWithSRGBRed:rr green:gg blue:bb alpha:1.0];
}

// A `{noteLink: UUID}` run is a whole-note link chip inside a paragraph. The
// chip needs an inline attachment on the note being written, so the run
// builder leaves a placeholder glyph carrying the target UUID and
// composeMaterializeNoteLinks turns it into the real chip. Only compose sets
// this flag (one request per process), so no other write can leave a
// placeholder behind.
static NSString * const kPendingNoteLinkAttribute = @"NotesCTLPendingNoteLink";
static BOOL gComposeNoteLinkRunsAllowed = NO;

// Build an inline-styled attributed string for a text block: either `runs` (an
// array of {text, bold?, italic?, underline?, strikethrough?, superscript?,
// highlight?, color?, link?} or {noteLink}) or a plain `text` string. Bold/italic use TTHints,
// named highlights use TTEmphasis, and the remaining styles use their native
// ICTT attributes.
static NSAttributedString *inlineAttributedForBlock(NSString *plainText, NSArray *runs, NSMutableArray<NSString *> *warnings) {
    if ([runs isKindOfClass:[NSArray class]] && runs.count) {
        NSMutableAttributedString *out = [[NSMutableAttributedString alloc] init];
        for (id runValue in runs) {
            if (![runValue isKindOfClass:[NSDictionary class]]) {
                continue;
            }
            NSDictionary *run = (NSDictionary *)runValue;
            NSString *text = [run[@"text"] isKindOfClass:[NSString class]] ? run[@"text"] : @"";
            if (run[@"noteLink"] != nil) {
                if (!gComposeNoteLinkRunsAllowed) {
                    failWithCode(
                        @"invalid_request",
                        @"noteLink runs work only in compose without preserveAttachments"
                    );
                }
                NSString *targetUUID = scopeUUIDString(run[@"noteLink"], @"run noteLink");
                if (text.length || run.count > (run[@"text"] != nil ? 2 : 1)) {
                    failWithCode(
                        @"invalid_request",
                        @"a noteLink run takes no text or formatting; Notes shows the target note's title"
                    );
                }
                [out appendAttributedString:[[NSAttributedString alloc]
                    initWithString:@"\uFFFC"
                        attributes:@{ kPendingNoteLinkAttribute: targetUUID }]];
                continue;
            }
            if (text.length == 0) {
                continue;
            }
            for (NSString *booleanKey in @[
                @"bold", @"italic", @"underline", @"strikethrough",
            ]) {
                id booleanValue = run[booleanKey];
                if (booleanValue != nil && !NCIsJSONBoolean(booleanValue)) {
                    failWithCode(
                        @"invalid_request",
                        [NSString stringWithFormat:@"%@ must be a boolean", booleanKey]
                    );
                }
            }
            NSMutableDictionary *attrs = [NSMutableDictionary dictionary];
            NSUInteger hints = 0;
            if ([run[@"bold"] respondsToSelector:@selector(boolValue)] && [run[@"bold"] boolValue]) {
                hints |= kTTHintsBold;
            }
            if ([run[@"italic"] respondsToSelector:@selector(boolValue)] && [run[@"italic"] boolValue]) {
                hints |= kTTHintsItalic;
            }
            if (hints) {
                attrs[kTTHintsAttribute] = @(hints);
            }
            if ([run[@"underline"] respondsToSelector:@selector(boolValue)] && [run[@"underline"] boolValue]) {
                attrs[kTTUnderlineAttribute] = @YES;
            }
            if ([run[@"strikethrough"] respondsToSelector:@selector(boolValue)] && [run[@"strikethrough"] boolValue]) {
                attrs[kTTStrikethroughAttribute] = @YES;
            }
            if ([run[@"superscript"] isKindOfClass:[NSNumber class]]) {
                attrs[kTTSuperscriptAttribute] = @([run[@"superscript"] integerValue] < 0 ? -1 : 1);
            }
            id linkValue = run[@"link"];
            if ([linkValue isKindOfClass:[NSString class]] && [(NSString *)linkValue length]) {
                NSURL *linkURL = NCValidatedExternalURL(linkValue, NO);
                if (!linkURL) {
                    // Stored as a raw string, a refused scheme (javascript:,
                    // file:, a host-less http:) would still save as a link.
                    failWithCode(@"invalid_request", @"run link is not an allowed URL");
                }
                attrs[NSLinkAttributeName] = linkURL;
            }
            id colorValue = run[@"color"];
            if ([colorValue isKindOfClass:[NSString class]] && [(NSString *)colorValue length]) {
                NSColor *color = colorFromHexString(colorValue);
                if (color) {
                    attrs[kTTColorAttribute] = (__bridge id)color.CGColor;
                } else {
                    [warnings addObject:[NSString stringWithFormat:@"invalid color '%@' ignored", colorValue]];
                }
            }
            id highlightValue = run[@"highlight"];
            if ([highlightValue isKindOfClass:[NSString class]] && [(NSString *)highlightValue length]) {
                NSNumber *highlightCode = highlightCodeForColorName(highlightValue);
                if (highlightCode) {
                    attrs[kTTEmphasisAttribute] = highlightCode;
                } else {
                    [warnings addObject:[NSString stringWithFormat:@"invalid highlight '%@' ignored", highlightValue]];
                }
            }
            [out appendAttributedString:[[NSAttributedString alloc] initWithString:text attributes:attrs]];
        }
        return out;
    }
    NSString *text = [plainText isKindOfClass:[NSString class]] ? plainText : @"";
    return [[NSAttributedString alloc] initWithString:text];
}

// Normalize a block's items into an array of {text, runs?} dictionaries. Accepts
// `items` (array of strings or {text,runs?} dicts) or a single `text` string.
static NSArray<NSDictionary *> *composeItemsFromBlock(NSDictionary *block) {
    NSMutableArray<NSDictionary *> *items = [NSMutableArray array];
    id itemsValue = block[@"items"];
    if ([itemsValue isKindOfClass:[NSArray class]]) {
        for (id item in (NSArray *)itemsValue) {
            if ([item isKindOfClass:[NSString class]]) {
                [items addObject:@{ @"text": item }];
            } else if ([item isKindOfClass:[NSDictionary class]]) {
                [items addObject:item];
            }
        }
        return items;
    }
    id textValue = block[@"text"];
    if ([textValue isKindOfClass:[NSString class]]) {
        NSDictionary *single = block[@"runs"] ? @{ @"text": textValue, @"runs": block[@"runs"] } : @{ @"text": textValue };
        [items addObject:single];
    } else if (block[@"runs"]) {
        [items addObject:@{ @"text": @"", @"runs": block[@"runs"] }];
    }
    return items;
}

// Apple Notes attaches a paragraph's ICTTParagraphStyle to the whole paragraph
// *including* its terminating newline: -[NSMutableAttributedString
// ic_addOrUpdateParagraphStyleAtRange:usingBlock:] widens the caller's range with
// -[NSString ic_paragraphRangeForRange:contentEnd:], which returns the range with
// the terminator and reports the content end separately. Styling only the text
// leaves every "\n" carrying no TTStyle at all, so the serialized note ends up
// with a bare run between paragraphs. That is invisible for heading / subheading /
// monospaced / checklist -- their style code differs from Body, so a reader closes
// the paragraph on the style change anyway -- but it silently drops the block-quote
// level, which rides on an otherwise ordinary Body style. Widen every paragraph
// style over its own terminator before the string reaches the mergeable string.
static void extendParagraphStylesOverTerminators(NSMutableAttributedString *string) {
    if (!string.length) {
        return;
    }
    NSString *text = [string.string copy];
    [text enumerateSubstringsInRange:NSMakeRange(0, text.length)
                             options:NSStringEnumerationByParagraphs
                          usingBlock:^(__unused NSString *substring,
                                       NSRange paragraphRange,
                                       NSRange enclosingRange,
                                       __unused BOOL *stop) {
        NSUInteger contentEnd = NSMaxRange(paragraphRange);
        NSUInteger paragraphEnd = NSMaxRange(enclosingRange);
        // Skip blank paragraphs (no style to carry) and the last paragraph of the
        // string (no terminator of its own).
        if (paragraphRange.length == 0 || contentEnd >= paragraphEnd) {
            return;
        }
        id paragraphStyle = [string attribute:kTTStyleAttribute
                                      atIndex:paragraphRange.location
                               effectiveRange:NULL];
        if (!paragraphStyle) {
            return;
        }
        [string addAttribute:kTTStyleAttribute
                       value:paragraphStyle
                       range:NSMakeRange(contentEnd, paragraphEnd - contentEnd)];
    }];
}

// Build one or more styled paragraphs (joined by "\n") for a list-like block.
// Each item becomes its own paragraph carrying `style` (and a per-item ICTTTodo
// for checklists / an optional block-quote level), indented by its own `indent`.
static NSAttributedString *styledParagraphsForItems(NSArray<NSDictionary *> *items,
                                                    NSUInteger style,
                                                    NSArray<NSNumber *> *checkedStates,
                                                    NSInteger blockQuoteLevel,
                                                    NSMutableArray<NSString *> *warnings) {
    NSMutableAttributedString *out = [[NSMutableAttributedString alloc] init];
    for (NSUInteger index = 0; index < items.count; index++) {
        NSDictionary *item = items[index];
        NSString *text = [item[@"text"] isKindOfClass:[NSString class]] ? item[@"text"] : @"";
        NSArray *runs = [item[@"runs"] isKindOfClass:[NSArray class]] ? item[@"runs"] : nil;
        NSAttributedString *inlineText = inlineAttributedForBlock(text, runs, warnings);
        if (out.length) {
            [out appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
        }
        NSUInteger start = out.length;
        [out appendAttributedString:inlineText];
        NSRange range = NSMakeRange(start, out.length - start);

        id todo = nil;
        if (style == kTTStyleChecklist) {
            BOOL done = index < checkedStates.count ? checkedStates[index].boolValue : NO;
            id perItemChecked = item[@"checked"];
            if ([perItemChecked respondsToSelector:@selector(boolValue)] && item[@"checked"]) {
                done = [perItemChecked boolValue];
            }
            todo = newChecklistTodo(done);
        }
        id paragraphStyle = newParagraphStyle(style, todo);
        if (paragraphStyle && blockQuoteLevel > 0 && NCResponds(paragraphStyle, @selector(setBlockQuoteLevel:))) {
            NCInstanceVoidNSUInteger(paragraphStyle, @selector(setBlockQuoteLevel:), (NSUInteger)blockQuoteLevel);
        }
        if ([item[@"indent"] isKindOfClass:[NSNumber class]] && NCResponds(paragraphStyle, @selector(setIndent:))) {
            NCInstanceVoidNSUInteger(paragraphStyle, @selector(setIndent:), MIN([item[@"indent"] unsignedIntegerValue], 16u));
        }
        if (index == 0 && [item[@"start"] isKindOfClass:[NSNumber class]] &&
            NCResponds(paragraphStyle, @selector(setStartingItemNumber:))) {
            // Notes takes the number a list starts at from its first item.
            NCInstanceVoidNSUInteger(paragraphStyle, @selector(setStartingItemNumber:), [item[@"start"] unsignedIntegerValue]);
        }
        if (paragraphStyle && range.length > 0) {
            [out addAttribute:kTTStyleAttribute value:paragraphStyle range:range];
        }
    }
    return out;
}

// Build the attributed content for a text-type block. Returns nil for
// non-text/unknown block types (the caller then treats it as an attachment or
// skips it). `handled` is set YES when the type is a recognized text block.
static NSAttributedString *attributedForTextBlock(NSString *type, NSDictionary *block, BOOL isCreate, BOOL *handled, NSMutableArray<NSString *> *warnings) {
    *handled = YES;
    NSString *text = [block[@"text"] isKindOfClass:[NSString class]] ? block[@"text"] : nil;
    NSArray *runs = [block[@"runs"] isKindOfClass:[NSArray class]] ? block[@"runs"] : nil;
    NSDictionary *item = runs ? @{ @"text": text ?: @"", @"runs": runs } : @{ @"text": text ?: @"" };

    if ([type isEqualToString:@"title"]) {
        NSUInteger style = isCreate ? kTTStyleTitle : kTTStyleHeading;
        return styledParagraphsForItems(@[item], style, @[], 0, warnings);
    }
    if ([type isEqualToString:@"heading"]) {
        return styledParagraphsForItems(@[item], kTTStyleHeading, @[], 0, warnings);
    }
    if ([type isEqualToString:@"subheading"]) {
        return styledParagraphsForItems(@[item], kTTStyleSubheading, @[], 0, warnings);
    }
    if ([type isEqualToString:@"body"] || [type isEqualToString:@"paragraph"]) {
        return styledParagraphsForItems(@[item], kTTStyleBody, @[], 0, warnings);
    }
    if ([type isEqualToString:@"quote"]) {
        return styledParagraphsForItems(@[item], kTTStyleBody, @[], 1, warnings);
    }
    if ([type isEqualToString:@"code"] || [type isEqualToString:@"monospaced"]) {
        return styledParagraphsForItems(@[item], kTTStyleMonospaced, @[], 0, warnings);
    }
    if ([type isEqualToString:@"bulleted"]) {
        return styledParagraphsForItems(composeItemsFromBlock(block), kTTStyleBulleted, @[], 0, warnings);
    }
    if ([type isEqualToString:@"dashed"]) {
        return styledParagraphsForItems(composeItemsFromBlock(block), kTTStyleDashed, @[], 0, warnings);
    }
    if ([type isEqualToString:@"numbered"]) {
        NSMutableArray<NSDictionary *> *items = [composeItemsFromBlock(block) mutableCopy];
        if (items.count && block[@"start"]) {
            items[0] = [items[0] mutableCopy];
            [(NSMutableDictionary *)items[0] setValue:block[@"start"] forKey:@"start"];
        }
        return styledParagraphsForItems(items, kTTStyleNumbered, @[], 0, warnings);
    }
    if ([type isEqualToString:@"checklist"]) {
        NSArray<NSDictionary *> *items = composeItemsFromBlock(block);
        NSArray<NSNumber *> *checked = boolArray(block[@"checked"], @"checked", 0);
        return styledParagraphsForItems(items, kTTStyleChecklist, checked, 0, warnings);
    }
    *handled = NO;
    return nil;
}

// The target UUIDs of every noteLink run in `blocks`, in block and item runs.
static NSArray<NSString *> *composeNoteLinkTargetUUIDs(NSArray *blocks) {
    NSMutableOrderedSet<NSString *> *targets = [NSMutableOrderedSet orderedSet];
    void (^scan)(id) = ^(id runsValue) {
        if (![runsValue isKindOfClass:[NSArray class]]) {
            return;
        }
        for (id run in (NSArray *)runsValue) {
            if ([run isKindOfClass:[NSDictionary class]] && run[@"noteLink"] != nil) {
                [targets addObject:scopeUUIDString(run[@"noteLink"], @"run noteLink")];
            }
        }
    };
    for (id block in blocks) {
        if (![block isKindOfClass:[NSDictionary class]]) {
            continue;
        }
        scan(block[@"runs"]);
        if ([block[@"items"] isKindOfClass:[NSArray class]]) {
            for (id item in (NSArray *)block[@"items"]) {
                if ([item isKindOfClass:[NSDictionary class]]) {
                    scan(item[@"runs"]);
                }
            }
        }
    }
    return targets.array;
}

// Replace each noteLink placeholder in `text` with a link chip owned by
// `note`. `targets` maps a target UUID to its already-checked note.
static NSAttributedString *composeMaterializeNoteLinks(
    NSAttributedString *text,
    id note,
    NSDictionary<NSString *, id> *targets,
    id context
) {
    if (!targets.count || !text.length) {
        return text;
    }
    NSMutableAttributedString *out = [text mutableCopy];
    [text enumerateAttribute:kPendingNoteLinkAttribute
                     inRange:NSMakeRange(0, text.length)
                     options:0
                  usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
        if (![value isKindOfClass:[NSString class]]) {
            return;
        }
        id target = targets[value];
        if (!target) {
            failWithCode(@"internal_error", @"noteLink target was not resolved");
        }
        // Two adjacent links to one note share an attribute range.
        for (NSUInteger index = range.location; index < NSMaxRange(range); index++) {
            NSAttributedString *glyph = noteLinkGlyphForTarget(note, target, context, NULL, NULL);
            id attachment = [glyph attribute:@"NSAttachment" atIndex:0 effectiveRange:NULL];
            NSRange one = NSMakeRange(index, 1);
            [out removeAttribute:kPendingNoteLinkAttribute range:one];
            [out addAttribute:@"NSAttachment" value:attachment range:one];
        }
    }];
    return out;
}

// Validate every deterministic compose failure before a note, attachment, or
// media object is created. Pasteboard bytes are captured once here as part of
// the plan so the materialization loop never performs a second external read
// that could fail after an earlier attachment already wrote native media.
static NSArray *composePreflightBlocks(NSArray *blocks, BOOL isCreate) {
    NSMutableArray *prepared = [NSMutableArray arrayWithCapacity:blocks.count];
    for (id blockValue in blocks) {
        if (![blockValue isKindOfClass:[NSDictionary class]]) {
            [prepared addObject:blockValue];
            continue;
        }
        NSDictionary *block = blockValue;
        NSString *type = [block[@"type"] isKindOfClass:[NSString class]]
            ? block[@"type"]
            : nil;
        if (!type.length || [type isEqualToString:@"divider"]) {
            [prepared addObject:block];
            continue;
        }

        BOOL handled = NO;
        NSMutableArray<NSString *> *warnings = [NSMutableArray array];
        (void)attributedForTextBlock(
            type, block, isCreate, &handled, warnings
        );
        if (handled) {
            [prepared addObject:block];
            continue;
        }

        if ([type isEqualToString:@"link"]) {
            NSString *linkMode = [block[@"linkMode"] isKindOfClass:[NSString class]]
                ? block[@"linkMode"]
                : @"rich";
            if (![@[@"rich", @"raw", @"hyperlink"] containsObject:linkMode]) {
                failWithCode(
                    @"invalid_request",
                    @"link block linkMode must be rich, raw, or hyperlink"
                );
            }
            if (![linkMode isEqualToString:@"rich"]) {
                NSString *urlString = [block[@"url"] isKindOfClass:[NSString class]]
                    ? block[@"url"]
                    : nil;
                if (!NCValidatedExternalURL(urlString, NO)) {
                    failWithCode(
                        @"invalid_request",
                        @"link block requires a valid url"
                    );
                }
                if ([linkMode isEqualToString:@"hyperlink"] &&
                    (![block[@"text"] isKindOfClass:[NSString class]] ||
                     ![block[@"text"] length])) {
                    failWithCode(
                        @"invalid_request",
                        @"hyperlink link block requires non-empty text"
                    );
                }
            }
            [prepared addObject:block];
            continue;
        }

        if ([type isEqualToString:@"attachment"]) {
            id pasteboardValue = block[@"pasteboard"];
            id fromPasteboardValue = block[@"fromPasteboard"];
            for (id booleanValue in @[
                pasteboardValue ?: [NSNull null],
                fromPasteboardValue ?: [NSNull null],
            ]) {
                if (booleanValue != [NSNull null] &&
                    !NCIsJSONBoolean(booleanValue)) {
                    failWithCode(
                        @"invalid_request",
                        @"attachment pasteboard fields must be booleans"
                    );
                }
            }
            BOOL fromPasteboard = [pasteboardValue boolValue] ||
                [fromPasteboardValue boolValue];
            if (fromPasteboard) {
                NSString *pasteboardName = nil;
                NSString *pasteboardUTI = nil;
                NSString *pasteboardError = nil;
                NSData *data = dataFromPasteboard(
                    &pasteboardName,
                    &pasteboardUTI,
                    &pasteboardError
                );
                if (!data) {
                    failWithCode(
                        @"invalid_request",
                        pasteboardError ?:
                            @"Pasteboard does not contain readable data"
                    );
                }
                NSMutableDictionary *captured = [block mutableCopy];
                captured[@"_notesctlPasteboardData"] = data;
                if (pasteboardName.length) {
                    captured[@"_notesctlPasteboardName"] = pasteboardName;
                }
                if (pasteboardUTI.length) {
                    captured[@"_notesctlPasteboardUTI"] = pasteboardUTI;
                }
                [prepared addObject:captured];
                continue;
            }
        }
        [prepared addObject:block];
    }
    return prepared;
}

// Create the ICInlineAttachment model object backing one divider line
// (typeUTI com.apple.notes.inlinetextattachment.dividerline). Notes DOES have
// a native divider on this build -- it is an inline text attachment like
// hashtags and mentions, created through this exact factory -- so `divider`
// blocks no longer downgrade to a blank paragraph when the factory exists.
// Returns nil when the factory is unavailable; callers fall back to the old
// blank-line rendering and say so.
static id newDividerInlineAttachment(id note) {
    Class inlineClass = NCClass(@"ICInlineAttachment");
    if (!inlineClass ||
        ![inlineClass respondsToSelector:@selector(newDividerLineAttachmentWithIdentifier:note:parentAttachment:)]) {
        return nil;
    }
    @try {
        NSString *identifier = [[NSUUID UUID] UUIDString];
        id attachment = ((id (*)(id, SEL, id, id, id))objc_msgSend)(
            inlineClass,
            @selector(newDividerLineAttachmentWithIdentifier:note:parentAttachment:),
            identifier, note, nil);
        if (attachment) {
            bumpCloudChangeCount(attachment, @"notesctl divider");
        }
        return attachment;
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

// Attributed content for one divider block: the U+FFFC glyph run referencing a
// freshly created divider inline attachment, or a blank body paragraph (plus a
// warning) when the native factory is unavailable in this process.
static NSAttributedString *dividerAttributedStringForNote(id note, NSMutableArray<NSString *> *warnings) {
    id inlineAttachment = newDividerInlineAttachment(note);
    NSAttributedString *glyph = inlineAttachment ? attachmentGlyphAttributedString(inlineAttachment) : nil;
    if (glyph.length) {
        return glyph;
    }
    [warnings addObject:@"divider rendered as a blank line (native divider unavailable in this process)"];
    return [[NSAttributedString alloc] initWithString:@""];
}

/// For @finally: ends an edit that began, ignoring what Notes throws while doing so.
static void endEditingIfBegun(id note, BOOL beganEditing) {
    if (!beganEditing) {
        return;
    }
    @try {
        NCInstanceVoid0(note, @selector(endEditing));
    } @catch (__unused NSException *exception) {
    }
}

// Create a table attachment for a `table` block. Cells are written through the
// native ICTable CRDT API (see populateTableAttachment); ICTable must be
// registered with the ICCRCoder or the serialized document loses its
// com.apple.notes.ICTable root type and the table renders empty.
static id composeCreateTableAttachment(id note, NSDictionary *block, NSMutableArray<NSString *> *warnings) {
    if (!NCResponds(note, @selector(addTableAttachment))) {
        [warnings addObject:@"table not created (unsupported in this process)"];
        return nil;
    }
    NSArray<NSArray<NSString *> *> *rows = nil;
    // `rows: []` asks for an empty table, like an absent `rows`.
    BOOL emptyRows = [block[@"rows"] isKindOfClass:[NSArray class]] && ![(NSArray *)block[@"rows"] count];
    if (block[@"rows"] != nil && block[@"rows"] != [NSNull null] && !emptyRows) {
        NSString *rowsError = nil;
        rows = normalizedTableRows(block[@"rows"], &rowsError);
        if (!rows) {
            [warnings addObject:[NSString stringWithFormat:@"table block skipped (%@)", rowsError ?: @"invalid rows"]];
            return nil;
        }
    }
    id attachment = nil;
    BOOL beganEditing = NO;
    @try {
        registerTableWithCRCoder();
        NCInstanceVoid0(note, @selector(beginEditing));
        beganEditing = YES;
        attachment = NCInstance0(note, @selector(addTableAttachment));
        if (attachment && rows) {
            populateTableAttachment(attachment, rows, warnings);
        }
    } @catch (__unused NSException *exception) {
        attachment = nil;
    } @finally {
        endEditingIfBegun(note, beganEditing);
    }
    if (!attachment) {
        [warnings addObject:@"table not created (unsupported in this process)"];
        return nil;
    }
    return attachment;
}

// Create the ICAttachment for an attachment-type block (link / attachment / table)
// WITHOUT placing its glyph (compose inserts the glyph in order afterwards). On
// success returns the attachment and, for links, sets *linkURLOut so the caller
// can fetch a rich preview once the glyph is in place.
static int editOpenRegularFile(NSString *path, NSString **errorOut);
static NSDictionary *editStageAttachmentFile(
    NSDictionary *block,
    NSString *sourcePath,
    int sourceDescriptor,
    NSString **stagingDirectoryInOut,
    NSString **errorOut
);
static BOOL editRemoveStagingDirectory(NSString *path, NSString **errorOut);
static id editCreateStagedFileAttachment(
    id note,
    NSDictionary *expectation,
    NSMutableArray<NSString *> *warnings
);
static BOOL editAttachmentOwnedByNote(id attachment, id note);
static NSUInteger editGlyphCount(
    NSAttributedString *snapshot,
    NSString *identifier,
    NSString *expectedUTI
);
static BOOL editVerifyFileAttachment(
    id attachment,
    NSDictionary *expectation,
    BOOL requirePersistedCopy,
    NSString **errorOut
);

static id composeCreateAttachment(
    NSString *type,
    NSDictionary *block,
    id note,
    NSURL **linkURLOut,
    NSMutableArray<NSString *> *warnings,
    NSString **stagingDirectoryInOut,
    NSDictionary **fileExpectationOut,
    NSString **errorOut
) {
    if ([type isEqualToString:@"link"]) {
        NSString *urlString = [block[@"url"] isKindOfClass:[NSString class]] ? block[@"url"] : nil;
        NSURL *url = NCValidatedExternalURL(urlString, YES);
        if (!url) {
            [warnings addObject:@"link block skipped (missing/invalid url)"];
            return nil;
        }
        if (!NCResponds(note, @selector(addURLAttachmentWithURL:))) {
            [warnings addObject:@"link block skipped (addURLAttachmentWithURL: unavailable)"];
            return nil;
        }
        id attachment = nil;
        BOOL beganEditing = NO;
        @try {
            NCInstanceVoid0(note, @selector(beginEditing));
            beganEditing = YES;
            attachment = ((id (*)(id, SEL, id))objc_msgSend)(note, @selector(addURLAttachmentWithURL:), url);
        } @catch (__unused NSException *exception) {
            attachment = nil;
        } @finally {
            endEditingIfBegun(note, beganEditing);
        }
        if (!attachment) {
            [warnings addObject:@"link block skipped (attachment creation failed)"];
            return nil;
        }
        if (linkURLOut) {
            *linkURLOut = url;
        }
        return attachment;
    }

    if ([type isEqualToString:@"attachment"]) {
        NSString *filePath = [block[@"file"] isKindOfClass:[NSString class]] ? block[@"file"] : nil;
        if (!filePath.length && [block[@"filePath"] isKindOfClass:[NSString class]]) {
            filePath = block[@"filePath"];
        }
        id pasteboardValue = block[@"pasteboard"];
        id fromPasteboardValue = block[@"fromPasteboard"];
        for (id booleanValue in @[
            pasteboardValue ?: [NSNull null],
            fromPasteboardValue ?: [NSNull null],
        ]) {
            if (booleanValue != [NSNull null] && !NCIsJSONBoolean(booleanValue)) {
                if (errorOut) {
                    *errorOut = @"attachment pasteboard fields must be booleans";
                }
                return nil;
            }
        }
        BOOL fromPasteboard = [pasteboardValue boolValue];
        if ([fromPasteboardValue boolValue]) {
            fromPasteboard = YES;
        }
        NSString *filename = [block[@"filename"] isKindOfClass:[NSString class]] ? block[@"filename"] : nil;
        NSString *uti = [block[@"uti"] isKindOfClass:[NSString class]] ? block[@"uti"] : nil;
        if (!filePath.length && !fromPasteboard) {
            if (errorOut) {
                *errorOut = @"attachment block requires file or pasteboard:true";
            }
            return nil;
        }
        id attachment = nil;
        if (filePath.length) {
            if (!stagingDirectoryInOut || !fileExpectationOut) {
                if (errorOut) {
                    *errorOut = @"attachment file staging was not initialized";
                }
                return nil;
            }
            NSString *expanded = [filePath stringByExpandingTildeInPath];
            NSString *sourceError = nil;
            int sourceDescriptor = editOpenRegularFile(expanded, &sourceError);
            if (sourceDescriptor < 0) {
                if (errorOut) {
                    *errorOut = sourceError ?: @"attachment source could not be opened safely";
                }
                return nil;
            }
            NSDictionary *expectation = editStageAttachmentFile(
                block,
                expanded,
                sourceDescriptor,
                stagingDirectoryInOut,
                &sourceError
            );
            close(sourceDescriptor);
            if (!expectation) {
                if (errorOut) {
                    *errorOut = sourceError ?: @"attachment source could not be staged safely";
                }
                return nil;
            }
            attachment = editCreateStagedFileAttachment(note, expectation, warnings);
            NSString *attachmentID = objectIdentifier(attachment);
            if (!attachment || !attachmentID.length) {
                if (errorOut) {
                    *errorOut = warnings.firstObject ?: @"staged attachment creation failed";
                }
                return nil;
            }
            NSMutableDictionary *identifiedExpectation = [expectation mutableCopy];
            identifiedExpectation[@"identifier"] = attachmentID;
            *fileExpectationOut = identifiedExpectation;
        } else {
            BOOL beganEditing = NO;
            @try {
                NCInstanceVoid0(note, @selector(beginEditing));
                beganEditing = YES;
                NSString *pasteboardName =
                    [block[@"_notesctlPasteboardName"] isKindOfClass:[NSString class]]
                        ? block[@"_notesctlPasteboardName"]
                        : nil;
                NSString *pasteboardUTI =
                    [block[@"_notesctlPasteboardUTI"] isKindOfClass:[NSString class]]
                        ? block[@"_notesctlPasteboardUTI"]
                        : nil;
                NSData *data =
                    [block[@"_notesctlPasteboardData"] isKindOfClass:[NSData class]]
                        ? block[@"_notesctlPasteboardData"]
                        : nil;
                if (!data) {
                    if (errorOut) {
                        *errorOut = @"Pasteboard attachment was not captured during compose preflight";
                    }
                    return nil;
                }
                NSString *resolvedUTI = uti.length ? uti : (pasteboardUTI.length ? pasteboardUTI : @"public.data");
                NSString *resolvedName = filename.length ? filename : pasteboardName;
                attachment = NCCreateDataAttachment(note, resolvedUTI, data, resolvedName);
            } @catch (__unused NSException *exception) {
                attachment = nil;
            } @finally {
                endEditingIfBegun(note, beganEditing);
            }
        }
        if (!attachment) {
            if (errorOut) {
                *errorOut = @"attachment creation failed";
            }
            return nil;
        }
        return attachment;
    }

    if ([type isEqualToString:@"table"]) {
        return composeCreateTableAttachment(note, block, warnings);
    }

    return nil;
}

static BOOL editTitleBlockHasText(NSDictionary *block);

// Copy-store tests use these barriers to put a second writer exactly between a
// guarded mutation and its conflict-aware save. The hooks are ignored for the
// live store and confined to the validated copy-store directory.
static NSString *privateTestSaveBarrier(
    NSString *environmentKey,
    NSString *label
) {
    if (!gValidatedPrivateStorePath.length || !gCopyStoreDir.length) {
        return nil;
    }
    NSString *barrier = [[[NSProcessInfo processInfo] environment]
        objectForKey:environmentKey];
    if (![barrier isKindOfClass:[NSString class]] || !barrier.length) {
        return nil;
    }
    NSString *barrierParent = canonicalStorePath(
        [barrier stringByDeletingLastPathComponent]
    );
    NSString *copyRoot = canonicalStorePath(gCopyStoreDir);
    NSString *barrierName = [barrier lastPathComponent];
    if (![barrier isAbsolutePath] || !isLiteralPathComponent(barrierName) ||
        ![barrierParent isEqualToString:copyRoot]) {
        return [NSString stringWithFormat:
            @"%@ test barrier must stay inside the validated copy-store directory",
            label];
    }
    NSString *canonicalBarrier = [copyRoot stringByAppendingPathComponent:barrierName];
    NSString *readyPath = [canonicalBarrier stringByAppendingString:@".ready"];
    NSString *releasePath = [canonicalBarrier stringByAppendingString:@".release"];
    int descriptor = open(
        [readyPath fileSystemRepresentation],
        O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW,
        0600
    );
    if (descriptor < 0) {
        return [NSString stringWithFormat:
            @"Could not create %@ test barrier: %s", label, strerror(errno)];
    }
    const char marker[] = "ready\n";
    ssize_t wrote = write(descriptor, marker, sizeof(marker) - 1);
    int closeResult = close(descriptor);
    if (wrote != (ssize_t)(sizeof(marker) - 1) || closeResult != 0) {
        return @"Could not publish compose test barrier readiness";
    }

    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:15.0];
    while ([deadline timeIntervalSinceNow] > 0) {
        struct stat releaseStat;
        if (lstat([releasePath fileSystemRepresentation], &releaseStat) == 0) {
            if (S_ISREG(releaseStat.st_mode)) {
                return nil;
            }
            return [NSString stringWithFormat:
                @"%@ test barrier release must be a regular file", label];
        }
        if (errno != ENOENT) {
            return [NSString stringWithFormat:
            @"Could not inspect %@ test barrier release: %s", label, strerror(errno)];
        }
        usleep(10000);
    }
    return [NSString stringWithFormat:
        @"Timed out waiting for %@ test barrier release", label];
}

static NSString *composeTestSaveBarrier(void) {
    return privateTestSaveBarrier(
        @"NOTESCTL_PRIVATE_TEST_COMPOSE_SAVE_BARRIER",
        @"Compose"
    );
}

static NSString *composePreviewTestSaveBarrier(void) {
    return privateTestSaveBarrier(
        @"NOTESCTL_PRIVATE_TEST_COMPOSE_PREVIEW_SAVE_BARRIER",
        @"Compose preview"
    );
}

// Fetch rich-link previews after the note body has already been saved, then
// store them in a second save under NSErrorMergePolicy. The fetch can take tens
// of seconds; holding the unsaved body across it let a concurrent writer's edit
// be overwritten by our stale copy. Previews are best effort: a failed fetch
// changes nothing, and a conflicting preview save is rolled back and reported
// as the returned warning. The committed body is never rewritten.
static NSString *persistLinkPreviewsAfterCommit(
    id context,
    NSArray *attachments,
    NSArray<NSURL *> *urls
) {
    NSManagedObjectContext *moc = [context isKindOfClass:[NSManagedObjectContext class]]
        ? (NSManagedObjectContext *)context
        : nil;
    NSUInteger count = MIN(attachments.count, urls.count);
    if (!count) {
        return nil;
    }
    BOOL previewChanged = NO;
    for (NSUInteger i = 0; i < count; i++) {
        @try {
            previewChanged = populateLinkPreview(attachments[i], urls[i]) || previewChanged;
        } @catch (__unused NSException *exception) {
        }
    }
    NSString *previewBarrierError = composePreviewTestSaveBarrier();
    if (previewBarrierError.length) {
        return previewBarrierError;
    }
    if (!previewChanged) {
        return nil;
    }
    if (!moc) {
        saveContext(context);
        return nil;
    }
    NSError *previewError = nil;
    if (!editSaveOnce(moc, &previewError)) {
        @try {
            [moc rollback];
        } @catch (__unused NSException *exception) {
        }
        return @"rich link preview could not be persisted after the note save";
    }
    return nil;
}

static NSString *scopeTestSaveBarrier(void) {
    return privateTestSaveBarrier(
        @"NOTESCTL_PRIVATE_TEST_SCOPE_SAVE_BARRIER",
        @"scope save"
    );
}

static BOOL composeSaveErrorIsConflict(NSError *error) {
    return error &&
        (error.userInfo[NSPersistentStoreSaveConflictsErrorKey] != nil ||
         error.userInfo[@"conflictList"] != nil);
}

static NSString *guardedSaveConflictCode(void) {
    return gScopeGuardActive
        ? (gScopeGuardSaveConflictCode ?: @"scope_conflict")
        : @"revision_conflict";
}

static void composeRollbackAndFail(
    NSManagedObjectContext *moc,
    NSString *stagingDirectory,
    NSString *code,
    NSString *message
) {
    @try {
        editCleanupInsertedObjects(moc);
        [moc rollback];
    } @catch (__unused NSException *exception) {
    }
    NSString *cleanupError = nil;
    if (!editRemoveStagingDirectory(stagingDirectory, &cleanupError)) {
        message = [NSString stringWithFormat:
            @"%@; attachment staging cleanup failed: %@",
            message ?: @"Could not save guarded compose",
            cleanupError ?: @"unknown cleanup error"];
    }
    failWithCode(code ?: @"save_failed", message ?: @"Could not save guarded compose");
}

static void composeFailAfterCommit(
    NSString *message,
    NSString *identifier,
    NSString *revisionBefore
) {
    output(@{
        @"status": @"error",
        @"code": @"verification_failed",
        @"message": message ?: @"Guarded compose verification failed after save",
        @"identifier": identifier ?: @"",
        @"revisionBefore": revisionBefore ?: [NSNull null],
        @"committed": @YES,
        @"indeterminate": @YES,
    });
    exit(1);
}

static NSDictionary *composeVerifyFileAttachments(
    NSString *noteIdentifier,
    NSArray<NSDictionary *> *fileExpectations
) {
    if (fileExpectations.count == 0) {
        return @{ @"verifiedCount": @0 };
    }
    NSString *path = nil;
    NSString *error = nil;
    NSManagedObjectContext *verifyContext = buildManagedObjectContext(&path, &error);
    if (!verifyContext) {
        return @{ @"error": error ?: @"Could not create a fresh verification context" };
    }
    id verifiedNote = resolveNote(noteIdentifier, verifyContext);
    if (!verifiedNote) {
        return @{ @"error": @"Composed note disappeared after attachment save" };
    }
    NSAttributedString *actual =
        mergeableAttributedStringContent(noteMergeableString(verifiedNote));
    if (!actual) {
        return @{ @"error": @"Could not read composed note after attachment save" };
    }
    for (NSDictionary *expectation in fileExpectations) {
        NSString *attachmentID = expectation[@"identifier"];
        NSString *expectedUTI = expectation[@"expectedUti"];
        if (!attachmentID.length ||
            editGlyphCount(actual, attachmentID, expectedUTI) != 1) {
            return @{
                @"error": @"A composed file attachment does not have exactly one persisted glyph",
            };
        }
        id attachment = fetchByIdentifier(
            verifyContext, @"ICAttachment", attachmentID
        );
        if (!editAttachmentOwnedByNote(attachment, verifiedNote)) {
            return @{
                @"error": @"A composed file attachment did not persist as an active child of the note",
            };
        }
        NSString *fileError = nil;
        if (!editVerifyFileAttachment(
                attachment, expectation, YES, &fileError)) {
            return @{
                @"error": fileError ?:
                    @"A composed file attachment failed persisted media verification",
            };
        }
    }
    return @{ @"verifiedCount": @(fileExpectations.count) };
}

static void composeRequireAttachmentPreservingBlocks(NSArray *blocks) {
    NSSet<NSString *> *textTypes = [NSSet setWithArray:@[
        @"title", @"heading", @"subheading", @"body", @"paragraph", @"quote", @"code",
        @"monospaced", @"bulleted", @"dashed", @"numbered", @"checklist",
    ]];
    for (NSUInteger index = 0; index < blocks.count; index++) {
        id blockValue = blocks[index];
        if (![blockValue isKindOfClass:[NSDictionary class]]) {
            failWithCode(
                @"invalid_request",
                @"Attachment-preserving compose requires every block to be an object"
            );
        }
        NSString *type = [blockValue[@"type"] isKindOfClass:[NSString class]]
            ? blockValue[@"type"]
            : nil;
        if ([textTypes containsObject:type]) {
            continue;
        }
        if ([type isEqualToString:@"link"]) {
            NSString *linkMode = [blockValue[@"linkMode"] isKindOfClass:[NSString class]]
                ? blockValue[@"linkMode"]
                : @"rich";
            if ([linkMode isEqualToString:@"raw"] ||
                [linkMode isEqualToString:@"hyperlink"]) {
                continue;
            }
            failWithCode(
                @"invalid_request",
                @"Attachment-preserving compose rejects rich link cards; use raw or hyperlink mode"
            );
        }
        failWithCode(
            @"invalid_request",
            [NSString stringWithFormat:
                @"Attachment-preserving compose rejects block %lu type '%@' because it can create an attachment",
                (unsigned long)index,
                type ?: @"<missing>"]
        );
    }
}

static NSUInteger composeResolveInsertBeforeHeading(
    id selectorValue,
    NSAttributedString *snapshot
) {
    if (selectorValue == nil) {
        return NSNotFound;
    }
    if (![selectorValue isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"insertBefore must be an object");
    }
    NSDictionary *selector = (NSDictionary *)selectorValue;
    editRejectUnknownKeys(
        selector,
        [NSSet setWithArray:@[
            @"kind", @"text", @"scope", @"match", @"occurrence",
            @"expectedCount", @"expectedStyle",
        ]],
        @"insertBefore selector"
    );
    if (![selector[@"kind"] isEqualToString:@"text"] ||
        ![selector[@"scope"] isEqualToString:@"body"] ||
        ![selector[@"match"] isEqualToString:@"equals"] ||
        ![selector[@"expectedStyle"] isEqualToString:@"heading"]) {
        failWithCode(
            @"invalid_request",
            @"insertBefore requires a body text selector with match 'equals' and expectedStyle 'heading'"
        );
    }
    NSString *literal = [selector[@"text"] isKindOfClass:[NSString class]]
        ? selector[@"text"]
        : nil;
    if (!literal.length ||
        [literal rangeOfString:@"\n"].location != NSNotFound ||
        [literal rangeOfString:@"\r"].location != NSNotFound ||
        [literal rangeOfString:@"\uFFFC"].location != NSNotFound) {
        failWithCode(
            @"invalid_request",
            @"insertBefore text must be a non-empty paragraph literal without newlines or attachment glyphs"
        );
    }
    id expectedValue = selector[@"expectedCount"];
    id occurrenceValue = selector[@"occurrence"];
    if (!editJSONNumberIsInteger(expectedValue, 1, 10000) ||
        !editJSONNumberIsInteger(occurrenceValue, 1, 10000)) {
        failWithCode(
            @"invalid_request",
            @"insertBefore occurrence and expectedCount must be integers from 1 through 10000"
        );
    }
    NSUInteger expectedCount = [expectedValue unsignedIntegerValue];
    NSUInteger occurrence = [occurrenceValue unsignedIntegerValue];
    if (occurrence > expectedCount) {
        failWithCode(
            @"invalid_request",
            @"insertBefore occurrence cannot exceed expectedCount"
        );
    }
    NSMutableArray<NSNumber *> *matches = [NSMutableArray array];
    NSString *fullText = snapshot.string ?: @"";
    if (snapshot.length) {
        [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                    options:NSStringEnumerationByParagraphs
                                 usingBlock:^(__unused NSString *substring,
                                              NSRange paragraphRange,
                                              __unused NSRange enclosingRange,
                                              __unused BOOL *stop) {
            if (!paragraphRange.length ||
                ![[fullText substringWithRange:paragraphRange]
                    isEqualToString:literal]) {
                return;
            }
            id style = [snapshot attribute:kTTStyleAttribute
                                   atIndex:paragraphRange.location
                            effectiveRange:NULL];
            if (paragraphStyleValue(style) == kTTStyleHeading) {
                [matches addObject:@(paragraphRange.location)];
            }
        }];
    }
    if (matches.count != expectedCount) {
        failWithCode(
            @"selector_conflict",
            [NSString stringWithFormat:
                @"insertBefore expected %lu exact heading matches but found %lu",
                (unsigned long)expectedCount,
                (unsigned long)matches.count]
        );
    }
    return [matches[occurrence - 1] unsignedIntegerValue];
}

static void handleComposeNote(NSDictionary *cmd, id context) {
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"mode", @"identifier", @"title", @"folder",
            @"account", @"blocks", @"dryRun", @"ifRevision",
            @"ifAttachmentSnapshotDigest", @"preserveAttachments",
            @"insertBefore", @"requireNonSystemPaper",
            @"scopeGuard", @"ifFolderIdentifier",
        ]],
        @"compose_note request"
    );
    NSManagedObjectContext *moc = [context isKindOfClass:[NSManagedObjectContext class]]
        ? (NSManagedObjectContext *)context
        : nil;
    NSString *mode = [cmd[@"mode"] isKindOfClass:[NSString class]] ? cmd[@"mode"] : @"create";
    if (![mode isEqualToString:@"create"] && ![mode isEqualToString:@"append"] && ![mode isEqualToString:@"prepend"]) {
        failWithCode(@"invalid_request", @"mode must be create, append, or prepend");
    }
    id blocksValue = cmd[@"blocks"];
    if (![blocksValue isKindOfClass:[NSArray class]] || [(NSArray *)blocksValue count] == 0) {
        failWithCode(@"invalid_request", @"blocks must be a non-empty array");
    }
    NSArray *blocks = (NSArray *)blocksValue;
    BOOL isCreate = [mode isEqualToString:@"create"];
    id dryRunValue = cmd[@"dryRun"];
    if (dryRunValue != nil && !NCIsJSONBoolean(dryRunValue)) {
        failWithCode(@"invalid_request", @"dryRun must be a boolean");
    }
    BOOL dryRun = [dryRunValue respondsToSelector:@selector(boolValue)]
        ? [dryRunValue boolValue]
        : NO;
    id ifRevisionValue = cmd[@"ifRevision"];
    if (ifRevisionValue != nil && ![ifRevisionValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"ifRevision must be a string");
    }
    NSString *ifRevision = [ifRevisionValue isKindOfClass:[NSString class]]
        ? ifRevisionValue
        : nil;
    if (ifRevisionValue != nil && !ifRevision.length) {
        failWithCode(@"invalid_request", @"ifRevision must not be empty");
    }
    id ifAttachmentSnapshotDigestValue = cmd[@"ifAttachmentSnapshotDigest"];
    if (ifAttachmentSnapshotDigestValue != nil &&
        ![ifAttachmentSnapshotDigestValue isKindOfClass:[NSString class]]) {
        failWithCode(
            @"invalid_request",
            @"ifAttachmentSnapshotDigest must be a string"
        );
    }
    NSString *ifAttachmentSnapshotDigest =
        [ifAttachmentSnapshotDigestValue isKindOfClass:[NSString class]]
            ? ifAttachmentSnapshotDigestValue
            : nil;
    if (ifAttachmentSnapshotDigestValue != nil &&
        !ifAttachmentSnapshotDigest.length) {
        failWithCode(
            @"invalid_request",
            @"ifAttachmentSnapshotDigest must not be empty"
        );
    }
    id preserveAttachmentsValue = cmd[@"preserveAttachments"];
    if (preserveAttachmentsValue != nil &&
        !NCIsJSONBoolean(preserveAttachmentsValue)) {
        failWithCode(@"invalid_request", @"preserveAttachments must be a boolean");
    }
    BOOL preserveAttachments =
        [preserveAttachmentsValue respondsToSelector:@selector(boolValue)]
            ? [preserveAttachmentsValue boolValue]
            : NO;
    id insertBeforeValue = cmd[@"insertBefore"];
    if (insertBeforeValue != nil &&
        ![insertBeforeValue isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"insertBefore must be an object");
    }
    id requireNonSystemPaperValue = cmd[@"requireNonSystemPaper"];
    if (requireNonSystemPaperValue != nil &&
        !NCIsJSONBoolean(requireNonSystemPaperValue)) {
        failWithCode(@"invalid_request", @"requireNonSystemPaper must be a boolean");
    }
    BOOL requireNonSystemPaper =
        [requireNonSystemPaperValue respondsToSelector:@selector(boolValue)]
            ? [requireNonSystemPaperValue boolValue]
            : NO;
    BOOL guardedApply =
        !dryRun &&
        ((isCreate && gScopeGuardActive) ||
         (!isCreate && ifRevision.length > 0));
    if (guardedApply && !moc) {
        failWithCode(
            @"context_unavailable",
            @"Guarded compose requires a Core Data context"
        );
    }
    if (isCreate &&
        (dryRunValue != nil || ifRevisionValue != nil ||
         ifAttachmentSnapshotDigestValue != nil || preserveAttachmentsValue != nil ||
         insertBeforeValue != nil ||
         requireNonSystemPaperValue != nil)) {
        failWithCode(
            @"invalid_request",
            @"compose create does not support dryRun, ifRevision, ifAttachmentSnapshotDigest, preserveAttachments, insertBefore, or requireNonSystemPaper"
        );
    }
    if (!preserveAttachments && ifAttachmentSnapshotDigestValue != nil) {
        failWithCode(
            @"invalid_request",
            @"ifAttachmentSnapshotDigest requires preserveAttachments"
        );
    }
    if (!preserveAttachments && insertBeforeValue != nil) {
        failWithCode(@"invalid_request", @"insertBefore requires preserveAttachments");
    }
    if (insertBeforeValue != nil && ![mode isEqualToString:@"append"]) {
        failWithCode(
            @"invalid_request",
            @"insertBefore is valid only for attachment-preserving append"
        );
    }
    if (preserveAttachments) {
        if (dryRun && ifAttachmentSnapshotDigestValue != nil) {
            failWithCode(
                @"invalid_request",
                @"Attachment-preserving compose dry-run does not accept ifAttachmentSnapshotDigest"
            );
        }
        if (!dryRun && (!ifRevision.length || !ifAttachmentSnapshotDigest.length)) {
            failWithCode(
                @"invalid_request",
                @"Attachment-preserving compose apply requires ifRevision and ifAttachmentSnapshotDigest from an identical dry run"
            );
        }
        composeRequireAttachmentPreservingBlocks(blocks);
    }
    NSString *requestedTitle = [cmd[@"title"] isKindOfClass:[NSString class]]
        ? cmd[@"title"]
        : @"";
    NSUInteger titleBlockCount = 0;
    NSUInteger firstTitleBlockIndex = NSNotFound;
    for (NSUInteger index = 0; index < blocks.count; index++) {
        id blockValue = blocks[index];
        id blockType = [blockValue isKindOfClass:[NSDictionary class]]
            ? blockValue[@"type"]
            : nil;
        if (![blockType isKindOfClass:[NSString class]] ||
            ![(NSString *)blockType isEqualToString:@"title"]) {
            continue;
        }
        titleBlockCount += 1;
        if (firstTitleBlockIndex == NSNotFound) {
            firstTitleBlockIndex = index;
        }
        if (!editTitleBlockHasText(blockValue)) {
            failWithCode(@"title_invariant", @"A title block must contain text");
        }
    }
    if (!isCreate && titleBlockCount > 0) {
        failWithCode(
            @"title_invariant",
            @"append and prepend cannot introduce a title block"
        );
    }
    if (isCreate &&
        (titleBlockCount > 1 ||
         (titleBlockCount == 1 &&
          (requestedTitle.length > 0 || firstTitleBlockIndex != 0)))) {
        failWithCode(
            @"title_invariant",
            @"create accepts one first title block or the title field, never both"
        );
    }
    // noteLink runs add an inline attachment, which an attachment-preserving
    // write must not do. Check every link target before anything is created.
    NSArray<NSString *> *noteLinkUUIDs = composeNoteLinkTargetUUIDs(blocks);
    if (noteLinkUUIDs.count && preserveAttachments) {
        failWithCode(
            @"invalid_request",
            @"Attachment-preserving compose does not accept noteLink runs; use link --mode note"
        );
    }
    if (noteLinkUUIDs.count && !moc) {
        failWithCode(@"context_unavailable", @"noteLink runs require a Core Data context");
    }
    gComposeNoteLinkRunsAllowed = !preserveAttachments;
    NSMutableDictionary<NSString *, id> *noteLinkTargets = [NSMutableDictionary dictionary];
    for (NSString *targetUUID in noteLinkUUIDs) {
        noteLinkTargets[targetUUID] = resolveNoteLinkTarget(targetUUID, @"noteLink target", moc);
    }
    NSArray *materializationBlocks = composePreflightBlocks(blocks, isCreate);

    // Resolve or create the target note.
    id note = nil;
    if (isCreate) {
        NSString *folderRef = [cmd[@"folder"] isKindOfClass:[NSString class]] ? cmd[@"folder"] : nil;
        NSString *accountRef = [cmd[@"account"] isKindOfClass:[NSString class]] ? cmd[@"account"] : nil;
        note = createNoteWithTitle(requestedTitle, folderRef, accountRef, context);
    } else {
        NSString *identifier = [cmd[@"identifier"] isKindOfClass:[NSString class]] ? cmd[@"identifier"] : nil;
        if (!identifier.length) {
            failWithCode(@"invalid_request", @"identifier is required for append/prepend");
        }
        note = resolveNote(identifier, context);
        if (!note) {
            failWithCode(@"invalid_request", @"Note not found");
        }
        requireUnlockedFetchedNote(note);
    }
    if (!note) {
        failWithCode(@"invalid_request", @"Could not resolve target note");
    }

    // Guarded append/prepend has to stop before *any* compose helper runs:
    // attachment construction calls NotesShared mutation APIs even before the
    // text splice.  Resolve the full attributed snapshot, safety state, Quick
    // Notes classification and revision here; a dry run returns immediately,
    // and a stale apply leaves attachment rows and note text untouched.
    NSString *revisionBefore = nil;
    NSDictionary *preservedAttachmentSnapshot = nil;
    NSString *preservedAttachmentSnapshotDigest = nil;
    NSSet<NSString *> *preservedDirtyAttachmentsBefore = nil;
    NSUInteger preservedInsertBeforeIndex = NSNotFound;
    if (!isCreate && (dryRun || ifRevision.length || requireNonSystemPaper)) {
        requireWritableNoteBody(note);
        if (requireNonSystemPaper) {
            requireNonSystemPaperNote(note, @"compose target");
        }
        if (dryRun || ifRevision.length) {
            if (preserveAttachments) {
                id mergeable = noteMergeableString(note);
                NSMutableAttributedString *liveContent =
                    mergeableAttributedStringContent(mergeable);
                if (!mergeable || !liveContent) {
                    failWithCode(
                        @"cloud_incomplete",
                        @"Note has no complete native attributed content for attachment-preserving compose"
                    );
                }
                NSString *attachmentError = nil;
                preservedAttachmentSnapshot =
                    composePreservedAttachmentSnapshot(note, &attachmentError);
                preservedAttachmentSnapshotDigest =
                    editCanonicalJSONObjectDigest(preservedAttachmentSnapshot);
                if (!preservedAttachmentSnapshot ||
                    !preservedAttachmentSnapshotDigest.length) {
                    failWithCode(
                        @"unsupported_note",
                        attachmentError ?:
                            @"Cannot fingerprint attachments for attachment-preserving compose"
                    );
                }
                revisionBefore = editRevision(note, [liveContent copy]);
                preservedInsertBeforeIndex = composeResolveInsertBeforeHeading(
                    insertBeforeValue,
                    [liveContent copy]
                );
                if (ifAttachmentSnapshotDigest.length &&
                    ![ifAttachmentSnapshotDigest
                        isEqualToString:preservedAttachmentSnapshotDigest]) {
                    failWithCode(
                        @"attachment_conflict",
                        @"Attachment snapshot changed before compose"
                    );
                }
                preservedDirtyAttachmentsBefore = editDirtyAttachmentObjectURIs(moc);
                if (preservedDirtyAttachmentsBefore.count != 0) {
                    failWithCode(
                        @"attachment_conflict",
                        @"Attachment objects were already dirty before attachment-preserving compose"
                    );
                }
            } else {
                revisionBefore = deleteNoteRevision(note);
            }
            if (ifRevision.length && ![ifRevision isEqualToString:revisionBefore]) {
                failWithCode(@"revision_conflict", @"Note revision changed before compose");
            }
            if (dryRun) {
                NSMutableDictionary *planned = [@{
                    @"status": @"planned",
                    @"dryRun": @YES,
                    @"identifier": objectIdentifier(note),
                    @"mode": mode,
                    @"blocksPlanned": @(blocks.count),
                    @"revisionBefore": revisionBefore,
                    @"requiredNonSystemPaper": @(requireNonSystemPaper),
                } mutableCopy];
                if (preserveAttachments) {
                    planned[@"preserveAttachments"] = @YES;
                    planned[@"attachmentSnapshotDigest"] =
                        preservedAttachmentSnapshotDigest;
                    planned[@"preservedAttachmentCount"] =
                        @([preservedAttachmentSnapshot[@"fingerprints"] count]);
                    if (insertBeforeValue != nil) {
                        planned[@"insertBefore"] = insertBeforeValue;
                        planned[@"placementVerified"] = @YES;
                    }
                }
                output(planned);
                return;
            }
        }
    }

    NSMutableArray<NSString *> *warnings = [NSMutableArray array];
    NSMutableArray<NSURL *> *pendingLinkURLs = [NSMutableArray array];
    NSMutableArray *pendingLinkAttachments = [NSMutableArray array];
    NSMutableArray *pendingAttachments = [NSMutableArray array];
    NSMutableArray<NSDictionary *> *fileExpectations = [NSMutableArray array];
    NSString *stagingDirectory = nil;
    NSUInteger blocksApplied = 0;

    // Build ONE combined attributed string: consecutive text blocks accumulate
    // with their paragraph styles + inline run attributes, and each attachment
    // block contributes a single U+FFFC glyph paragraph at its position so text
    // and attachments interleave in the given order.
    NSMutableAttributedString *composed = [[NSMutableAttributedString alloc] init];
    @try {
        for (id blockValue in materializationBlocks) {
            if (![blockValue isKindOfClass:[NSDictionary class]]) {
                [warnings addObject:@"skipped a block that is not an object"];
                continue;
            }
            NSDictionary *block = (NSDictionary *)blockValue;
            NSString *type = [block[@"type"] isKindOfClass:[NSString class]] ? block[@"type"] : nil;
            if (!type.length) {
                [warnings addObject:@"skipped a block with no type"];
                continue;
            }

            if ([type isEqualToString:@"divider"]) {
                // Needs the note (the glyph references a fresh ICInlineAttachment
                // on it), so it cannot live in attributedForTextBlock.
                NSAttributedString *dividerContent = dividerAttributedStringForNote(note, warnings);
                if (blocksApplied) {
                    [composed appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
                }
                [composed appendAttributedString:dividerContent];
                blocksApplied += 1;
                continue;
            }

            BOOL handled = NO;
            NSAttributedString *textContent = attributedForTextBlock(type, block, isCreate, &handled, warnings);
            if (handled) {
                textContent = composeMaterializeNoteLinks(textContent, note, noteLinkTargets, moc);
                if (blocksApplied) {
                    [composed appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
                }
                [composed appendAttributedString:textContent];
                blocksApplied += 1;
                continue;
            }

            if ([type isEqualToString:@"link"]) {
                NSString *linkMode = [block[@"linkMode"] isKindOfClass:[NSString class]] ? block[@"linkMode"] : @"rich";
                if (![linkMode isEqualToString:@"rich"] &&
                    ![linkMode isEqualToString:@"raw"] &&
                    ![linkMode isEqualToString:@"hyperlink"]) {
                    composeRollbackAndFail(
                        moc,
                        stagingDirectory,
                        @"invalid_request",
                        @"link block linkMode must be rich, raw, or hyperlink"
                    );
                }
                if (![linkMode isEqualToString:@"rich"]) {
                    NSString *urlString = [block[@"url"] isKindOfClass:[NSString class]] ? block[@"url"] : nil;
                    NSURL *url = NCValidatedExternalURL(urlString, NO);
                    if (!url) {
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            @"invalid_request",
                            @"link block requires a valid url"
                        );
                    }
                    NSString *displayText = urlString;
                    if ([linkMode isEqualToString:@"hyperlink"]) {
                        displayText = [block[@"text"] isKindOfClass:[NSString class]] ? block[@"text"] : nil;
                        if (!displayText.length) {
                            composeRollbackAndFail(
                                moc,
                                stagingDirectory,
                                @"invalid_request",
                                @"hyperlink link block requires non-empty text"
                            );
                        }
                    }
                    NSAttributedString *linkText = bodyLinkAttributedString(displayText, url);
                    if (!linkText.length) {
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            @"internal_error",
                            @"Could not build inline link block"
                        );
                    }
                    if (blocksApplied) {
                        [composed appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
                    }
                    [composed appendAttributedString:linkText];
                    blocksApplied += 1;
                    continue;
                }
            }

            if ([type isEqualToString:@"link"] || [type isEqualToString:@"attachment"] || [type isEqualToString:@"table"]) {
                NSURL *linkURL = nil;
                NSDictionary *fileExpectation = nil;
                NSString *attachmentError = nil;
                id attachment = composeCreateAttachment(type, block, note,
                    &linkURL,
                    warnings,
                    &stagingDirectory,
                    &fileExpectation,
                    &attachmentError
                );
                if (!attachment) {
                    if ([type isEqualToString:@"attachment"] &&
                        attachmentError.length) {
                        BOOL fileAttachment =
                            [block[@"file"] isKindOfClass:[NSString class]] ||
                            [block[@"filePath"] isKindOfClass:[NSString class]];
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            fileAttachment
                                ? @"materialization_failed"
                                : @"invalid_request",
                            attachmentError
                        );
                    }
                    if (attachmentError.length) {
                        [warnings addObject:attachmentError];
                    }
                    continue;   // warning already recorded
                }
                NSAttributedString *glyph = attachmentGlyphAttributedString(attachment);
                if (!glyph) {
                    if (fileExpectation) {
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            @"materialization_failed",
                            @"File attachment has no native glyph"
                        );
                    }
                    [warnings addObject:[NSString stringWithFormat:@"%@ block created but glyph could not be placed", type]];
                    continue;
                }
                if (fileExpectation) {
                    NSString *fileError = nil;
                    if (!editAttachmentOwnedByNote(attachment, note) ||
                        !editVerifyFileAttachment(
                            attachment, fileExpectation, NO, &fileError)) {
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            @"materialization_failed",
                            fileError ?:
                                @"File attachment failed native ownership verification"
                        );
                    }
                    NSString *cleanupError = nil;
                    if (!editRemoveStagingDirectory(
                            stagingDirectory, &cleanupError)) {
                        composeRollbackAndFail(
                            moc,
                            stagingDirectory,
                            @"materialization_failed",
                            [NSString stringWithFormat:
                                @"Attachment staging cleanup failed: %@",
                                cleanupError ?: @"unknown cleanup error"]
                        );
                    }
                    // NCCreateDataAttachment has already consumed the validated
                    // bytes. Remove this capability-backed staging directory now,
                    // before a later block can fail, and require the post-save
                    // verifier to find an independent native media copy.
                    stagingDirectory = nil;
                    [fileExpectations addObject:fileExpectation];
                }
                if (blocksApplied) {
                    [composed appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
                }
                [composed appendAttributedString:glyph];
                if (linkURL) {
                    [pendingLinkURLs addObject:linkURL];
                    [pendingLinkAttachments addObject:attachment];
                }
                [pendingAttachments addObject:attachment];
                blocksApplied += 1;
                continue;
            }

            [warnings addObject:[NSString stringWithFormat:@"unknown block type '%@' skipped", type]];
        }
    } @catch (NSException *exception) {
        composeRollbackAndFail(
            moc,
            stagingDirectory,
            @"materialization_failed",
            exception.reason ?: @"Could not compose note content"
        );
    }

    if (blocksApplied == 0 || composed.length == 0) {
        composeRollbackAndFail(
            moc,
            stagingDirectory,
            @"invalid_request",
            @"No blocks could be applied"
        );
    }

    // Splice the composed unit into the note, preserving block order.
    @try {
        id mergeable = NCInstance0(note, @selector(mergeableString));
        if (![mergeable respondsToSelector:@selector(replaceCharactersInRange:withAttributedString:)]) {
            composeRollbackAndFail(
                moc,
                stagingDirectory,
                @"internal_error",
                @"Note text storage is not editable in this process"
            );
        }
        id rawString = ((id (*)(id, SEL))objc_msgSend)(mergeable, @selector(string));
        NSString *full = [rawString isKindOfClass:[NSString class]]
            ? (NSString *)rawString
            : ([rawString respondsToSelector:@selector(string)] ? ((id (*)(id, SEL))objc_msgSend)(rawString, @selector(string)) : @"");
        if (![full isKindOfClass:[NSString class]]) {
            full = @"";
        }

        NSMutableAttributedString *insertion = [[NSMutableAttributedString alloc] init];
        NSUInteger insertIndex;
        if (preservedInsertBeforeIndex != NSNotFound) {
            if (preservedInsertBeforeIndex > full.length) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"selector_conflict",
                    @"insertBefore heading moved outside the current note body"
                );
            }
            insertIndex = preservedInsertBeforeIndex;
            [insertion appendAttributedString:composed];
            [insertion appendAttributedString:
                [[NSAttributedString alloc] initWithString:@"\n"]];
        } else if ([mode isEqualToString:@"prepend"]) {
            // Insert as one unit after the title line, above the existing body.
            // A title-only note has no newline yet: append a separator carrying
            // the title's style before the new content instead of inserting at
            // index zero and silently turning the prepended body into the title.
            NSRange nl = [full rangeOfString:@"\n"];
            if (nl.location != NSNotFound) {
                insertIndex = nl.location + 1;
                [insertion appendAttributedString:composed];
                if (full.length > insertIndex) {
                    [insertion appendAttributedString:
                        [[NSAttributedString alloc] initWithString:@"\n"]];
                }
            } else if (full.length > 0) {
                insertIndex = full.length;
                NSAttributedString *separator =
                    [[NSAttributedString alloc] initWithString:@"\n"];
                NSAttributedString *existing =
                    mergeableAttributedStringContent(mergeable);
                if (existing.length == full.length) {
                    // Terminator-first, like every paragraph: a title that
                    // ends in a token glyph has no style on its last character.
                    id titleStyle = editOpenLastParagraphStyle(existing);
                    if (titleStyle) {
                        separator = [[NSAttributedString alloc]
                            initWithString:@"\n"
                                attributes:@{ kTTStyleAttribute: titleStyle }];
                    }
                }
                [insertion appendAttributedString:separator];
                [insertion appendAttributedString:composed];
            } else {
                insertIndex = 0;
                [insertion appendAttributedString:composed];
            }
        } else {
            // create / append: add at the growing end, separated from any existing
            // content (e.g. the freshly-created Title line) by a leading newline.
            insertIndex = full.length;
            if (full.length > 0 && [full characterAtIndex:full.length - 1] != '\n') {
                // This separator becomes the terminator of the note's existing last
                // paragraph, which lives outside `insertion`, so the widening pass
                // below cannot style it. Carry that paragraph's own style onto it,
                // or appending silently strips its block-quote level (Notes styles
                // every terminator; see extendParagraphStylesOverTerminators).
                NSAttributedString *separator = [[NSAttributedString alloc] initWithString:@"\n"];
                NSAttributedString *existing = mergeableAttributedStringContent(mergeable);
                if (existing.length == full.length) {
                    separator = paragraphBreakClosingBody(existing);
                }
                [insertion appendAttributedString:separator];
            }
            [insertion appendAttributedString:composed];
        }
        extendParagraphStylesOverTerminators(insertion);

        NCInstanceVoid0(note, @selector(beginEditing));
        ((void (*)(id, SEL, NSRange, id))objc_msgSend)(mergeable, @selector(replaceCharactersInRange:withAttributedString:), NSMakeRange(insertIndex, 0), insertion);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
    } @catch (NSException *exception) {
        composeRollbackAndFail(
            moc,
            stagingDirectory,
            @"materialization_failed",
            exception.reason ?: @"Could not splice composed content"
        );
    }

    for (id attachment in pendingAttachments) {
        bumpCloudChangeCount(attachment, @"notesctl compose");
    }

    __block NSAttributedString *expectedPreservedBody = nil;
    __block NSDictionary *verifiedPreservedResult = nil;
    @try {
        if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
            ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, isCreate);
        }
        stampNoteDates(note, isCreate);
        if (preserveAttachments) {
            if (pendingAttachments.count != 0) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"attachment_conflict",
                    @"Attachment-preserving compose unexpectedly staged a new attachment"
                );
            }
            NSString *attachmentError = nil;
            NSDictionary *attachmentsBeforeSave =
                composePreservedAttachmentSnapshot(note, &attachmentError);
            NSSet<NSString *> *dirtyBeforeLock = editDirtyAttachmentObjectURIs(moc);
            if (!attachmentsBeforeSave ||
                ![attachmentsBeforeSave isEqual:preservedAttachmentSnapshot] ||
                ![dirtyBeforeLock isEqual:preservedDirtyAttachmentsBefore]) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"attachment_conflict",
                    attachmentError ?:
                        @"Attachment-preserving compose changed an attachment before save"
                );
            }
            NSSet<NSString *> *lockedAttachmentURIs =
                composeEnlistPreservedAttachments(
                    note,
                    preservedAttachmentSnapshot,
                    moc,
                    &attachmentError
                );
            if (!lockedAttachmentURIs) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"unsupported_attachment",
                    attachmentError ?:
                        @"Cannot enlist preserved attachments for optimistic locking"
                );
            }
            [moc processPendingChanges];
            NSDictionary *attachmentsAfterLock =
                composePreservedAttachmentSnapshot(note, &attachmentError);
            NSSet<NSString *> *dirtyAfterLock = editDirtyAttachmentObjectURIs(moc);
            if (!attachmentsAfterLock ||
                ![attachmentsAfterLock isEqual:preservedAttachmentSnapshot] ||
                ![dirtyAfterLock isEqual:lockedAttachmentURIs]) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"attachment_conflict",
                    attachmentError ?:
                        @"Attachment-preserving compose changed or failed to lock the attachment snapshot"
                );
            }
            expectedPreservedBody = [mergeableAttributedStringContent(
                noteMergeableString(note)
            ) copy];
            if (!expectedPreservedBody) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    @"cloud_incomplete",
                    @"Could not freeze the expected composed body before save"
                );
            }
        }
        if (guardedApply) {
            NSString *barrierError = composeTestSaveBarrier();
            if (barrierError.length) {
                composeRollbackAndFail(
                    moc, stagingDirectory, @"test_barrier_failed", barrierError
                );
            }
            NSError *saveError = nil;
            if (!editSaveOnce(moc, &saveError)) {
                composeRollbackAndFail(
                    moc,
                    stagingDirectory,
                    composeSaveErrorIsConflict(saveError)
                        ? guardedSaveConflictCode()
                        : @"save_failed",
                    saveError.localizedDescription ?: @"Could not save guarded compose"
                );
            }
        } else {
            saveContext(context);
        }
    } @catch (NSException *exception) {
        @try {
            editCleanupInsertedObjects(moc);
            [moc rollback];
        } @catch (__unused NSException *cleanupException) {
        }
        (void)editRemoveStagingDirectory(stagingDirectory, nil);
        failException(@"Could not save composed note", exception);
    }

    NSDictionary *verifiedFileResult = composeVerifyFileAttachments(
        objectIdentifier(note), fileExpectations
    );
    NSString *fileVerificationError =
        [verifiedFileResult[@"error"] isKindOfClass:[NSString class]]
            ? verifiedFileResult[@"error"]
            : nil;
    NSString *stagingCleanupError = nil;
    if (!editRemoveStagingDirectory(
            stagingDirectory, &stagingCleanupError) &&
        !fileVerificationError.length) {
        fileVerificationError = [NSString stringWithFormat:
            @"Attachment staging cleanup failed after save: %@",
            stagingCleanupError ?: @"unknown cleanup error"];
    }
    if (fileVerificationError.length) {
        composeFailAfterCommit(
            fileVerificationError,
            objectIdentifier(note),
            revisionBefore
        );
    }

    if (preserveAttachments) {
        if (gCopyStoreDir.length &&
            [[[[NSProcessInfo processInfo] environment]
                objectForKey:@"NOTESCTL_PRIVATE_TEST_COMPOSE_PRESERVE_FAIL_POSTREAD"]
                isEqualToString:@"1"]) {
            composeFailAfterCommit(
                @"Injected attachment-preserving compose postread failure",
                objectIdentifier(note),
                revisionBefore
            );
        }
        verifiedPreservedResult = composeVerifyPreservedResult(
            objectIdentifier(note),
            expectedPreservedBody,
            preservedAttachmentSnapshot
        );
        NSString *verificationError =
            [verifiedPreservedResult[@"error"] isKindOfClass:[NSString class]]
                ? verifiedPreservedResult[@"error"]
                : nil;
        if (verificationError.length) {
            composeFailAfterCommit(
                verificationError,
                objectIdentifier(note),
                revisionBefore
            );
        }
    }

    // Rich previews are fetched only after the note body has committed (see
    // persistLinkPreviewsAfterCommit), guarded or not.
    NSString *previewWarning = persistLinkPreviewsAfterCommit(
        context, pendingLinkAttachments, pendingLinkURLs
    );
    if (previewWarning.length) {
        [warnings addObject:previewWarning];
    }

    NSMutableDictionary *response = [NSMutableDictionary dictionary];
    response[@"status"] = isCreate ? @"created" : @"updated";
    NSString *noteID = objectIdentifier(note);
    if (noteID.length) {
        response[@"identifier"] = noteID;
    }
    response[@"blocksApplied"] = @(blocksApplied);
    response[@"warnings"] = warnings;
    response[@"fileAttachmentsVerified"] =
        verifiedFileResult[@"verifiedCount"] ?: @0;
    if (revisionBefore.length) {
        response[@"revisionBefore"] = revisionBefore;
    }
    if (requireNonSystemPaperValue != nil) {
        response[@"requiredNonSystemPaper"] = @(requireNonSystemPaper);
    }
    if (preserveAttachments) {
        response[@"preserveAttachments"] = @YES;
        response[@"attachmentsPreserved"] = @YES;
        response[@"attachmentSnapshotDigest"] =
            preservedAttachmentSnapshotDigest;
        response[@"preservedAttachmentCount"] =
            @([preservedAttachmentSnapshot[@"fingerprints"] count]);
        response[@"revisionAfter"] = verifiedPreservedResult[@"revisionAfter"];
        response[@"attributedDigest"] = verifiedPreservedResult[@"attributedDigest"];
        if (insertBeforeValue != nil) {
            response[@"insertBefore"] = insertBeforeValue;
            response[@"placementVerified"] = @YES;
        }
    }
    output(response);
}

#pragma mark - edit_note

static const NSUInteger kMaxEditOperations = 256;
static const NSUInteger kMaxEditTargets = 10000;

static void editRejectUnknownKeys(
    NSDictionary *object,
    NSSet<NSString *> *allowed,
    NSString *label
) {
    for (id key in object) {
        if (![key isKindOfClass:[NSString class]] || ![allowed containsObject:key]) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:@"%@ contains unknown field '%@'", label, key]
            );
        }
    }
}

static BOOL editJSONNumberIsInteger(id value, NSInteger minimum, NSInteger maximum) {
    if (![value isKindOfClass:[NSNumber class]] ||
        CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID()) {
        return NO;
    }
    double raw = [(NSNumber *)value doubleValue];
    NSInteger integer = [(NSNumber *)value integerValue];
    return isfinite(raw) && floor(raw) == raw && integer >= minimum && integer <= maximum;
}

static id editValueForKey(id object, NSString *key) {
    if (!object || !key.length) {
        return nil;
    }
    @try {
        return [object valueForKey:key];
    } @catch (__unused NSException *exception) {
        return nil;
    }
}

static BOOL editBoolForSelector(id object, SEL selector) {
    @try {
        return NCResponds(object, selector) &&
            ((BOOL (*)(id, SEL))objc_msgSend)(object, selector);
    } @catch (__unused NSException *exception) {
        return NO;
    }
}

static BOOL editBoolForKey(id object, NSString *key) {
    id value = editValueForKey(object, key);
    return [value respondsToSelector:@selector(boolValue)] && [value boolValue];
}

static NSString *editHexDigest(NSData *data) {
    if (!data) {
        return nil;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, digest);
    NSMutableString *hex = [NSMutableString stringWithCapacity:CC_SHA256_DIGEST_LENGTH * 2];
    for (NSUInteger index = 0; index < CC_SHA256_DIGEST_LENGTH; index++) {
        [hex appendFormat:@"%02x", digest[index]];
    }
    return [@"sha256:" stringByAppendingString:hex];
}

// The attributes a revision or body digest covers. A paragraph's UUID is left
// out: a note last saved before paragraph UUIDs existed stores none, and
// NotesShared invents new ones on every load, so a digest that included them
// would never match between a plan and its apply.
static NSDictionary *editCanonicalAttributes(NSDictionary *attributes) {
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    NSArray<NSString *> *keys = [[attributes allKeys] sortedArrayUsingSelector:@selector(compare:)];
    for (id keyValue in keys) {
        if (![keyValue isKindOfClass:[NSString class]]) {
            continue;
        }
        id safe = jsonSafeAttributeValue(attributes[keyValue]);
        if ([keyValue isEqualToString:kTTStyleAttribute] &&
            [safe isKindOfClass:[NSDictionary class]]) {
            NSMutableDictionary *style = [safe mutableCopy];
            [style removeObjectForKey:@"uuid"];
            safe = style;
        }
        if (safe) {
            result[keyValue] = safe;
        }
    }
    return result;
}

static NSDictionary *editAttributedSnapshotObject(NSAttributedString *snapshot) {
    NSMutableArray<NSDictionary *> *runs = [NSMutableArray array];
    NSMutableArray<NSString *> *attachmentIdentifiers = [NSMutableArray array];
    if (snapshot.length) {
        [snapshot enumerateAttributesInRange:NSMakeRange(0, snapshot.length)
                                     options:0
                                  usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attributes,
                                               NSRange range,
                                               __unused BOOL *stop) {
            [runs addObject:@{
                @"location": @(range.location),
                @"length": @(range.length),
                @"attributes": editCanonicalAttributes(attributes),
            }];
            NSString *attachmentID = attachmentIdentifierFromTTAttachment(attributes[@"NSAttachment"]);
            if (attachmentID.length) {
                [attachmentIdentifiers addObject:attachmentID];
            }
        }];
    }
    return @{
        @"text": snapshot.string ?: @"",
        @"runs": runs,
        @"attachmentIdentifiers": attachmentIdentifiers,
    };
}

static NSString *editAttributedDigest(NSAttributedString *snapshot) {
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:editAttributedSnapshotObject(snapshot)
                                                   options:NSJSONWritingSortedKeys
                                                     error:&error];
    return data && !error ? editHexDigest(data) : nil;
}

static NSDictionary *editSemanticAttributes(NSDictionary *attributes) {
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    NSArray<NSString *> *keys = [[attributes allKeys] sortedArrayUsingSelector:@selector(compare:)];
    for (id keyValue in keys) {
        if (![keyValue isKindOfClass:[NSString class]] ||
            [keyValue isEqualToString:@"TTTimestamp"]) {
            continue;
        }
        id safe = jsonSafeAttributeValue(attributes[keyValue]);
        if ([keyValue isEqualToString:kTTStyleAttribute] &&
            [safe isKindOfClass:[NSDictionary class]]) {
            NSMutableDictionary *style = [safe mutableCopy];
            [style removeObjectForKey:@"uuid"];
            [style removeObjectForKey:@"todoUUID"];
            safe = style;
        }
        if (safe) {
            result[keyValue] = safe;
        }
    }
    return result;
}

static NSString *editSemanticAttributedDigest(NSAttributedString *snapshot) {
    NSMutableArray<NSMutableDictionary *> *runs = [NSMutableArray array];
    if (snapshot.length) {
        [snapshot enumerateAttributesInRange:NSMakeRange(0, snapshot.length)
                                     options:0
                                  usingBlock:^(NSDictionary<NSAttributedStringKey, id> *attributes,
                                               NSRange range,
                                               __unused BOOL *stop) {
            NSDictionary *semantic = editSemanticAttributes(attributes);
            NSMutableDictionary *previous = runs.lastObject;
            if (previous &&
                [previous[@"attributes"] isEqual:semantic] &&
                [previous[@"location"] unsignedIntegerValue] +
                    [previous[@"length"] unsignedIntegerValue] == range.location) {
                previous[@"length"] =
                    @([previous[@"length"] unsignedIntegerValue] + range.length);
            } else {
                [runs addObject:[@{
                    @"location": @(range.location),
                    @"length": @(range.length),
                    @"attributes": semantic,
                } mutableCopy]];
            }
        }];
    }
    NSDictionary *object = @{
        @"text": snapshot.string ?: @"",
        @"runs": runs,
    };
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object
                                                   options:NSJSONWritingSortedKeys
                                                     error:&error];
    return data && !error ? editHexDigest(data) : nil;
}

static NSString *editRevision(id note, NSAttributedString *snapshot) {
    NSMutableDictionary *state = [NSMutableDictionary dictionaryWithDictionary:
        editAttributedSnapshotObject(snapshot)];
    // Inline tokens carry their payload on an ICInlineAttachment record rather
    // than in the attributed string; fingerprint it so a tag or mention whose
    // text changed reads as a changed revision.
    state[@"inlineTokens"] = editInlineTokenFingerprints(note, snapshot);
    state[@"inlineRecords"] = editInlineRecordFingerprints(note);
    NSMutableDictionary *noteState = [NSMutableDictionary dictionary];
    for (NSString *key in @[
        @"modificationDate",
        @"stateModificationDate",
        @"dateForLastTitleModification",
        @"changeCount",
        @"cloudState",
        @"needsInitialFetchFromCloud",
        @"needsToBeFetchedFromCloud",
        @"markedForDeletion",
    ]) {
        id value = editValueForKey(note, key);
        if ([value isKindOfClass:[NSDate class]]) {
            noteState[key] = @([(NSDate *)value timeIntervalSinceReferenceDate]);
        } else if ([value isKindOfClass:[NSString class]] ||
                   [value isKindOfClass:[NSNumber class]]) {
            noteState[key] = value;
        }
    }
    id folder = NCInstance0(note, @selector(folder));
    NSString *folderIdentifier = objectIdentifier(folder);
    if (folderIdentifier.length) {
        noteState[@"folderIdentifier"] = folderIdentifier;
    }
    if ([folder isKindOfClass:[NSManagedObject class]]) {
        NSURL *folderURI = [[(NSManagedObject *)folder objectID] URIRepresentation];
        if (folderURI.absoluteString.length) {
            noteState[@"folderObjectURI"] = folderURI.absoluteString;
        }
    }
    noteState[@"isDeletedOrInTrash"] = @(
        editBoolForSelector(note, @selector(isDeletedOrInTrash))
    );
    noteState[@"isPasswordProtectedAndLocked"] = @(
        editBoolForSelector(note, @selector(isPasswordProtectedAndLocked))
    );
    noteState[@"isSharedViaICloud"] = @(
        editBoolForSelector(note, @selector(isSharedViaICloud))
    );
    noteState[@"isSharedThroughParent"] = @(
        editBoolForSelector(note, @selector(isSharedThroughParent))
    );
    noteState[@"isPubliclySharedOrHasInvitees"] = @(
        editBoolForSelector(note, @selector(isPubliclySharedOrHasInvitees))
    );
    noteState[@"isSharedViaICloudFolder"] = @(
        editBoolForSelector(note, @selector(isSharedViaICloudFolder))
    );
    BOOL systemPaperKnown = NO;
    BOOL isSystemPaper = noteSystemPaperState(note, &systemPaperKnown);
    noteState[@"isSystemPaper"] = @(isSystemPaper);
    noteState[@"isSystemPaperKnown"] = @(systemPaperKnown);
    if ([note isKindOfClass:[NSManagedObject class]]) {
        NSURL *uri = [[(NSManagedObject *)note objectID] URIRepresentation];
        if (uri.absoluteString.length) {
            noteState[@"objectURI"] = uri.absoluteString;
        }
    }
    state[@"note"] = noteState;
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:state
                                                   options:NSJSONWritingSortedKeys
                                                     error:&error];
    return data && !error ? editHexDigest(data) : nil;
}

// Whether a note or folder is shared through iCloud, on its own or through a
// folder above it.
static BOOL objectIsShared(id object) {
    return editBoolForSelector(object, @selector(isSharedViaICloud)) ||
        editBoolForSelector(object, @selector(isSharedThroughParent)) ||
        editBoolForSelector(object, @selector(isPubliclySharedOrHasInvitees)) ||
        editBoolForSelector(object, @selector(isSharedViaICloudFolder));
}

// No move or delete, guarded or not, touches a shared note. Moving one changes
// who can see it, and deleting one removes it for everyone or leaves the
// share, depending on who owns it. Notes.app asks before each; this helper
// cannot.
static void relocationRequireUnshared(id note) {
    if (objectIsShared(note)) {
        failWithCode(
            @"unsupported_note",
            @"Cannot move or delete a shared note; do that in Notes"
        );
    }
}

// A guarded move or delete needs a note a body writer accepts that is not
// shared.
static void relocationRequireSafeNote(id note) {
    requireWritableNoteBody(note);
    relocationRequireUnshared(note);
}

// Every body writer: the note must be active and folder-backed, as Notes.app
// requires before it allows an edit. A shared note passes, guarded or not,
// unless the share lets this user only view it: a guarded revision covers the
// note's shared state, and Notes.app syncs the change to the other people.
static void requireWritableNoteBody(id note) {
    if (!note) {
        failWithCode(@"invalid_request", @"Note not found");
    }
    if (objectMarkedForDeletion(note) ||
        editBoolForSelector(note, @selector(isDeletedOrInTrash)) ||
        ([note isKindOfClass:[NSManagedObject class]] && [(NSManagedObject *)note isDeleted])) {
        failWithCode(@"unsupported_note", @"Cannot modify a deleted or trashed note");
    }
    id folder = NCInstance0(note, @selector(folder));
    if (!folder) {
        failWithCode(
            @"unsupported_note",
            @"Cannot modify an inactive note with no folder"
        );
    }
    if (folderIsTrash(folder)) {
        failWithCode(@"unsupported_note", @"Cannot modify a deleted or trashed note");
    }
    requireUnlockedFetchedNote(note);
}

// A locked note keeps its body encrypted, and a note still fetching from
// iCloud may not have its body yet. -[ICNote document] can yield an empty or
// stale document for both, and saving an edit to it would replace the real
// body, or put plain text into a locked note. A shared note the user may only
// view is refused here too.
static void requireUnlockedFetchedNote(id note) {
    if (editBoolForSelector(note, @selector(isPasswordProtectedAndLocked))) {
        failWithCode(@"unsupported_note", @"Cannot modify a locked note");
    }
    // iCloud rejects a change from a view-only participant, which would leave
    // this Mac's copy different from everyone else's.
    if (editBoolForSelector(note, @selector(isSharedReadOnly))) {
        failWithCode(
            @"unsupported_note",
            @"Cannot modify a shared note you can only view"
        );
    }
    if (editBoolForSelector(note, @selector(needsInitialFetchFromCloudCheckingParent)) ||
        editBoolForKey(note, @"needsInitialFetchFromCloud") ||
        editBoolForKey(note, @"needsToBeFetchedFromCloud")) {
        failWithCode(@"cloud_incomplete", @"Cannot modify a note whose cloud content is incomplete");
    }
}

static NSRange editParagraphContentRange(NSString *text, NSRange range) {
    if (!text.length || range.location == NSNotFound || NSMaxRange(range) > text.length) {
        return NSMakeRange(NSNotFound, 0);
    }
    NSUInteger start = 0;
    NSUInteger end = 0;
    NSUInteger contentsEnd = 0;
    [text getParagraphStart:&start end:&end contentsEnd:&contentsEnd forRange:range];
    return NSMakeRange(start, contentsEnd - start);
}

static BOOL editRangeContainsForbiddenText(NSAttributedString *snapshot, NSRange range) {
    if (range.location == NSNotFound || NSMaxRange(range) > snapshot.length) {
        return YES;
    }
    NSString *value = [snapshot.string substringWithRange:range];
    return [value rangeOfString:@"\n"].location != NSNotFound ||
        [value rangeOfString:@"\r"].location != NSNotFound ||
        [value rangeOfString:@"\uFFFC"].location != NSNotFound;
}

static NSDictionary *editTargetRecord(
    NSString *kind,
    NSRange range,
    NSRange paragraphRange,
    id attachment,
    NSString *attachmentIdentifier,
    NSString *attachmentUTI
) {
    NSMutableDictionary *record = [NSMutableDictionary dictionaryWithDictionary:@{
        @"kind": kind ?: @"",
        @"range": [NSValue valueWithRange:range],
        @"paragraphRange": [NSValue valueWithRange:paragraphRange],
    }];
    if (attachment) {
        record[@"attachment"] = attachment;
    }
    if (attachmentIdentifier.length) {
        record[@"attachmentIdentifier"] = attachmentIdentifier;
    }
    if (attachmentUTI.length) {
        record[@"attachmentUti"] = attachmentUTI;
    }
    return record;
}

static NSArray<NSDictionary *> *editResolveTextSelector(
    NSDictionary *selector,
    NSAttributedString *snapshot
) {
    NSString *literal = [selector[@"text"] isKindOfClass:[NSString class]]
        ? selector[@"text"]
        : nil;
    if (!literal.length) {
        failWithCode(@"invalid_request", @"text selector requires a non-empty literal");
    }
    if ([literal rangeOfString:@"\n"].location != NSNotFound ||
        [literal rangeOfString:@"\r"].location != NSNotFound ||
        [literal rangeOfString:@"\uFFFC"].location != NSNotFound) {
        failWithCode(@"invalid_request", @"text selector literal cannot contain a newline or attachment glyph");
    }
    NSString *scope = [selector[@"scope"] isKindOfClass:[NSString class]]
        ? selector[@"scope"]
        : @"body";
    if (![@[@"body", @"title", @"all"] containsObject:scope]) {
        failWithCode(@"invalid_request", @"text selector scope must be body, title, or all");
    }
    // `match` defaults to "substring".  "equals" matches only a whole in-scope
    // paragraph whose entire visible text is the literal, so a line that is
    // only "Photos" does not collide with the note's own prose.
    NSString *matchMode = [selector[@"match"] isKindOfClass:[NSString class]]
        ? selector[@"match"]
        : @"substring";
    if (![@[@"substring", @"equals"] containsObject:matchMode]) {
        failWithCode(@"invalid_request", @"text selector match must be substring or equals");
    }
    BOOL equalsMode = [matchMode isEqualToString:@"equals"];
    id expectedValue = selector[@"expectedCount"];
    if (!editJSONNumberIsInteger(expectedValue, 1, 10000)) {
        failWithCode(@"invalid_request", @"text selector expectedCount must be an integer from 1 through 10000");
    }
    NSUInteger expectedCount = [expectedValue unsignedIntegerValue];
    // `occurrence` narrows an already-verified match set to one target.  It never
    // relaxes `expectedCount`: the document must still contain exactly
    // `expectedCount` matches, so an ambiguity that appeared since the plan was
    // written still fails loudly instead of editing the wrong paragraph.
    id occurrenceValue = selector[@"occurrence"];
    NSUInteger occurrence = 0;
    if (occurrenceValue != nil) {
        if (!editJSONNumberIsInteger(occurrenceValue, 1, 10000)) {
            failWithCode(@"invalid_request", @"text selector occurrence must be an integer from 1 through 10000");
        }
        occurrence = [occurrenceValue unsignedIntegerValue];
        if (occurrence > expectedCount) {
            failWithCode(@"invalid_request", @"text selector occurrence cannot exceed expectedCount");
        }
    }
    NSMutableArray<NSDictionary *> *matches = [NSMutableArray array];
    // Matches outside the scope, so a miss can name the scope that has them.
    NSMutableArray<NSDictionary *> *elsewhere = [NSMutableArray array];
    NSString *fullText = snapshot.string ?: @"";
    if (snapshot.length) {
        [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                    options:NSStringEnumerationByParagraphs
                                 usingBlock:^(__unused NSString *substring,
                                              NSRange paragraphRange,
                                              NSRange enclosingRange,
                                              __unused BOOL *stop) {
            if (!paragraphRange.length) {
                return;
            }
            // Terminator-first, like every other paragraph reader: a title
            // that starts with a tag or mention chip has no Title style on
            // its first character, and would otherwise count as body.
            id paragraphStyle = editParagraphStyleForRange(
                snapshot, paragraphRange, enclosingRange
            );
            BOOL isTitle = paragraphStyleValue(paragraphStyle) == kTTStyleTitle;
            BOOL outOfScope = ([scope isEqualToString:@"title"] && !isTitle) ||
                ([scope isEqualToString:@"body"] && isTitle);
            NSMutableArray<NSDictionary *> *target = outOfScope ? elsewhere : matches;
            if (equalsMode) {
                // ByParagraphs yields the content range without its terminator,
                // so an equal paragraph can hold neither a newline nor a U+FFFC
                // glyph -- the literal was already rejected for both.
                if ([[fullText substringWithRange:paragraphRange] isEqualToString:literal]) {
                    [target addObject:editTargetRecord(
                        @"text", paragraphRange, paragraphRange, nil, nil, nil
                    )];
                }
                return;
            }
            NSUInteger cursor = paragraphRange.location;
            NSUInteger paragraphEnd = NSMaxRange(paragraphRange);
            while (cursor < paragraphEnd) {
                NSRange searchRange = NSMakeRange(cursor, paragraphEnd - cursor);
                NSRange found = [fullText rangeOfString:literal options:0 range:searchRange];
                if (found.location == NSNotFound) {
                    break;
                }
                if (!editRangeContainsForbiddenText(snapshot, found)) {
                    [target addObject:editTargetRecord(
                        @"text", found, paragraphRange, nil, nil, nil
                    )];
                }
                cursor = NSMaxRange(found);
            }
        }];
    }
    if (matches.count != expectedCount) {
        NSString *message = [NSString stringWithFormat:
            @"text selector expected %lu matches but found %lu",
            (unsigned long)expectedCount,
            (unsigned long)matches.count];
        if (!matches.count && elsewhere.count) {
            NSString *other = [scope isEqualToString:@"body"] ? @"title" : @"body";
            message = [message stringByAppendingFormat:
                @" in the %@, but the text is in the %@ (%lu %@). Use scope \"%@\" or \"all\"",
                scope, other, (unsigned long)elsewhere.count,
                elsewhere.count == 1 ? @"match" : @"matches", other];
        }
        failWithCode(@"selector_conflict", message);
    }
    if (occurrence) {
        return @[matches[occurrence - 1]];
    }
    return matches;
}

// A blank selector names a paragraph style, never a literal, because a blank
// paragraph has no literal to name.  `body` and `title` are deliberately absent:
// blank body paragraphs are ordinary spacing, and a note's title is not one of
// the rows this exists to remove.
static NSUInteger editBlankStyleValueForName(NSString *name) {
    static NSDictionary<NSString *, NSNumber *> *styles = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        styles = @{
            @"heading": @(kTTStyleHeading),
            @"subheading": @(kTTStyleSubheading),
            @"bulleted": @(kTTStyleBulleted),
            @"dashed": @(kTTStyleDashed),
            @"numbered": @(kTTStyleNumbered),
            @"checklist": @(kTTStyleChecklist),
        };
    });
    NSNumber *value = name.length ? styles[name] : nil;
    return value ? value.unsignedIntegerValue : NSNotFound;
}

// Blank means "carries nothing a reader would see".  Whitespace-only counts,
// but a paragraph holding an attachment glyph never does, so an image-only or
// token-only row can never be swept up as empty.
static BOOL editParagraphTextIsBlank(NSString *paragraphText) {
    if ([paragraphText rangeOfString:@"\uFFFC"].location != NSNotFound) {
        return NO;
    }
    NSCharacterSet *whitespace = [NSCharacterSet whitespaceAndNewlineCharacterSet];
    return [paragraphText stringByTrimmingCharactersInSet:whitespace].length == 0;
}

static NSArray<NSDictionary *> *editResolveBlankSelector(
    NSDictionary *selector,
    NSAttributedString *snapshot
) {
    NSString *styleName = [selector[@"style"] isKindOfClass:[NSString class]]
        ? selector[@"style"]
        : nil;
    NSUInteger wantedStyle = editBlankStyleValueForName(styleName);
    if (wantedStyle == NSNotFound) {
        failWithCode(
            @"invalid_request",
            @"blank selector style must be heading, subheading, checklist, bulleted, dashed, or numbered"
        );
    }
    id expectedValue = selector[@"expectedCount"];
    if (!editJSONNumberIsInteger(expectedValue, 1, 10000)) {
        failWithCode(@"invalid_request", @"blank selector expectedCount must be an integer from 1 through 10000");
    }
    NSUInteger expectedCount = [expectedValue unsignedIntegerValue];
    id occurrenceValue = selector[@"occurrence"];
    NSUInteger occurrence = 0;
    if (occurrenceValue != nil) {
        if (!editJSONNumberIsInteger(occurrenceValue, 1, 10000)) {
            failWithCode(@"invalid_request", @"blank selector occurrence must be an integer from 1 through 10000");
        }
        occurrence = [occurrenceValue unsignedIntegerValue];
        if (occurrence > expectedCount) {
            failWithCode(@"invalid_request", @"blank selector occurrence cannot exceed expectedCount");
        }
    }
    NSMutableArray<NSDictionary *> *matches = [NSMutableArray array];
    NSString *fullText = snapshot.string ?: @"";
    if (snapshot.length) {
        [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                    options:NSStringEnumerationByParagraphs
                                 usingBlock:^(__unused NSString *substring,
                                              NSRange paragraphRange,
                                              NSRange enclosingRange,
                                              __unused BOOL *stop) {
            // Unlike every other paragraph walk in this file, an empty
            // paragraphRange is the point of this one -- but its location still
            // has to address a real character to carry a style.
            if (paragraphRange.location >= snapshot.length) {
                return;
            }
            if (!editParagraphTextIsBlank([fullText substringWithRange:paragraphRange])) {
                return;
            }
            // For an empty paragraph that character is the terminator, which is
            // where an otherwise contentless styled row keeps its style.
            id paragraphStyle = [snapshot attribute:kTTStyleAttribute
                                            atIndex:paragraphRange.location
                                     effectiveRange:NULL];
            if (paragraphStyleValue(paragraphStyle) != wantedStyle) {
                return;
            }
            // The target range takes in the paragraph terminator, because
            // deleting an empty paragraph's contents would change nothing:
            // the row only disappears when its separator goes with it.
            NSRange targetRange = NSIntersectionRange(
                enclosingRange, NSMakeRange(0, snapshot.length)
            );
            if (!targetRange.length) {
                return;
            }
            [matches addObject:editTargetRecord(
                @"blank", targetRange, paragraphRange, nil, nil, nil
            )];
        }];
    }
    if (matches.count != expectedCount) {
        failWithCode(
            @"selector_conflict",
            [NSString stringWithFormat:
                @"blank selector expected %lu matches but found %lu",
                (unsigned long)expectedCount,
                (unsigned long)matches.count]
        );
    }
    if (occurrence) {
        return @[matches[occurrence - 1]];
    }
    return matches;
}

// A styled selector addresses a paragraph by style and position alone, with no
// literal to quote and no requirement that the paragraph be empty.  It exists
// for anchors a caller cannot name: a Notes subheading whose visible text lives
// in an inline chip decodes as empty text, so a text selector has nothing to
// match, and the blank selector refuses any paragraph holding an attachment
// glyph on purpose.  Because the caller cannot quote the target, a styled
// selector is only ever an anchor -- handleEditNote restricts it to
// insert_after -- and it never selects anything for destruction.
static NSArray<NSDictionary *> *editResolveStyledSelector(
    NSDictionary *selector,
    NSAttributedString *snapshot
) {
    NSString *styleName = [selector[@"style"] isKindOfClass:[NSString class]]
        ? selector[@"style"]
        : nil;
    NSUInteger wantedStyle = editBlankStyleValueForName(styleName);
    if (wantedStyle == NSNotFound) {
        failWithCode(
            @"invalid_request",
            @"styled selector style must be heading, subheading, checklist, bulleted, dashed, or numbered"
        );
    }
    id expectedValue = selector[@"expectedCount"];
    if (!editJSONNumberIsInteger(expectedValue, 1, 10000)) {
        failWithCode(@"invalid_request", @"styled selector expectedCount must be an integer from 1 through 10000");
    }
    NSUInteger expectedCount = [expectedValue unsignedIntegerValue];
    id occurrenceValue = selector[@"occurrence"];
    NSUInteger occurrence = 0;
    if (occurrenceValue != nil) {
        if (!editJSONNumberIsInteger(occurrenceValue, 1, 10000)) {
            failWithCode(@"invalid_request", @"styled selector occurrence must be an integer from 1 through 10000");
        }
        occurrence = [occurrenceValue unsignedIntegerValue];
        if (occurrence > expectedCount) {
            failWithCode(@"invalid_request", @"styled selector occurrence cannot exceed expectedCount");
        }
    }
    NSMutableArray<NSDictionary *> *matches = [NSMutableArray array];
    NSString *fullText = snapshot.string ?: @"";
    if (snapshot.length) {
        [fullText enumerateSubstringsInRange:NSMakeRange(0, fullText.length)
                                    options:NSStringEnumerationByParagraphs
                                 usingBlock:^(__unused NSString *substring,
                                              NSRange paragraphRange,
                                              NSRange enclosingRange,
                                              __unused BOOL *stop) {
            // An empty styled paragraph keeps its style on its terminator, so
            // this location addresses a real character either way.
            if (paragraphRange.location >= snapshot.length) {
                return;
            }
            // Terminator-first: a token-only paragraph has no paragraph style
            // on the token itself, and skipping it would defeat the selector.
            id paragraphStyle = editParagraphStyleForRange(
                snapshot, paragraphRange, enclosingRange
            );
            if (paragraphStyleValue(paragraphStyle) != wantedStyle) {
                return;
            }
            [matches addObject:editTargetRecord(
                @"styled", paragraphRange, paragraphRange, nil, nil, nil
            )];
        }];
    }
    if (matches.count != expectedCount) {
        failWithCode(
            @"selector_conflict",
            [NSString stringWithFormat:
                @"styled selector expected %lu matches but found %lu",
                (unsigned long)expectedCount,
                (unsigned long)matches.count]
        );
    }
    if (occurrence) {
        return @[matches[occurrence - 1]];
    }
    return matches;
}

// Turn a resolved anchor paragraph into the zero-length target an insert_after
// writes through.  Notes stores a paragraph's style on its terminator, so where
// the insertion lands decides what the new content inherits:
//
//   * anchor followed by a terminator -> insert at the start of the next
//     paragraph and give the inserted run its own trailing terminator, so the
//     anchor keeps its style and the last inserted block keeps its own;
//   * anchor at the very end of the note (no terminator of its own) -> insert
//     at the end and lead with a separator carrying the ANCHOR's style, which
//     becomes the anchor's terminator.  A bare "\n" there would strip that
//     style and silently turn a heading into body text.
//
// Nothing about the anchor's own range is touched, so group and list runs
// survive: an insert between two checklist rows or inside a Links group adds
// paragraphs within that run rather than reflowing it.
static NSDictionary *editInsertTargetForAnchor(
    NSDictionary *anchor,
    NSAttributedString *snapshot
) {
    NSRange paragraphRange = [anchor[@"paragraphRange"] rangeValue];
    if (paragraphRange.location == NSNotFound || paragraphRange.location > snapshot.length) {
        failWithCode(@"selector_conflict", @"anchor paragraph is no longer valid");
    }
    NSString *text = snapshot.string ?: @"";
    NSUInteger start = text.length;
    NSUInteger end = text.length;
    NSUInteger contentsEnd = text.length;
    if (paragraphRange.location < text.length) {
        [text getParagraphStart:&start
                            end:&end
                    contentsEnd:&contentsEnd
                       forRange:NSMakeRange(paragraphRange.location, 0)];
    }
    BOOL hasTerminator = end > contentsEnd;
    // Same terminator-first rule as the styled matcher: an anchor whose content
    // is an attachment token carries no paragraph style on the token, and a
    // separator built from that would silently demote the row to body text.
    id anchorStyle = editParagraphStyleForRange(
        snapshot,
        NSMakeRange(start, contentsEnd - start),
        NSMakeRange(start, end - start)
    );
    NSMutableDictionary *record = [NSMutableDictionary dictionaryWithDictionary:@{
        @"kind": @"insert",
        @"range": [NSValue valueWithRange:NSMakeRange(end, 0)],
        @"paragraphRange": [NSValue valueWithRange:NSMakeRange(start, contentsEnd - start)],
        @"anchorKind": anchor[@"kind"] ?: @"",
        @"insertNeedsTerminator": @(hasTerminator),
    }];
    if (!hasTerminator && anchorStyle) {
        record[@"insertSeparatorStyle"] = anchorStyle;
    }
    return record;
}

static BOOL editAttachmentOwnedByNote(id attachment, id note) {
    if (!attachment || objectMarkedForDeletion(attachment)) {
        return NO;
    }
    id owner = editValueForKey(attachment, @"note");
    if (!managedObjectsRepresentSameRecord(owner, note)) {
        return NO;
    }
    id parent = editValueForKey(attachment, @"parentAttachment");
    return parent == nil || parent == [NSNull null];
}

static NSArray<NSDictionary *> *editResolveAttachmentSelector(
    NSDictionary *selector,
    id note,
    NSAttributedString *snapshot,
    NSManagedObjectContext *moc,
    BOOL requireGlyphOnlyParagraph
) {
    NSString *identifier = [selector[@"identifier"] isKindOfClass:[NSString class]]
        ? selector[@"identifier"]
        : nil;
    if (!identifier.length) {
        failWithCode(@"invalid_request", @"attachment selector requires identifier");
    }
    if (!editJSONNumberIsInteger(selector[@"expectedCount"], 1, 1)) {
        failWithCode(@"invalid_request", @"attachment selector expectedCount must be exactly 1");
    }
    NSString *expectedUTI = [selector[@"expectedUti"] isKindOfClass:[NSString class]]
        ? selector[@"expectedUti"]
        : nil;
    NSMutableArray<NSDictionary *> *matches = [NSMutableArray array];
    if (snapshot.length) {
        [snapshot enumerateAttribute:@"NSAttachment"
                             inRange:NSMakeRange(0, snapshot.length)
                             options:0
                          usingBlock:^(id value, NSRange range, __unused BOOL *stop) {
            NSString *foundIdentifier = attachmentIdentifierFromTTAttachment(value);
            if (![foundIdentifier isEqualToString:identifier]) {
                return;
            }
            NSString *foundUTI = attachmentUTIFromTTAttachment(value);
            if (expectedUTI.length && ![foundUTI isEqualToString:expectedUTI]) {
                failWithCode(@"selector_conflict", @"attachment UTI no longer matches expectedUti");
            }
            if (range.length != 1 ||
                range.location >= snapshot.length ||
                [snapshot.string characterAtIndex:range.location] != 0xFFFC) {
                failWithCode(@"selector_conflict", @"attachment selector did not resolve to one native glyph");
            }
            NSRange paragraphRange = editParagraphContentRange(snapshot.string, range);
            [matches addObject:editTargetRecord(
                @"attachment", range, paragraphRange, nil, identifier, foundUTI
            )];
        }];
    }
    if (matches.count != 1) {
        failWithCode(
            @"selector_conflict",
            [NSString stringWithFormat:
                @"attachment selector expected 1 glyph but found %lu",
                (unsigned long)matches.count]
        );
    }
    if (requireGlyphOnlyParagraph) {
        NSRange glyphRange = [matches.firstObject[@"range"] rangeValue];
        NSRange paragraphRange = [matches.firstObject[@"paragraphRange"] rangeValue];
        if (!NSEqualRanges(glyphRange, paragraphRange)) {
            failWithCode(
                @"incompatible_selection",
                @"A non-empty attachment block replacement requires a glyph-only paragraph"
            );
        }
    }
    id attachment = NCInstance1(note, @selector(attachmentWithIdentifier:), identifier);
    if (!attachment) {
        attachment = fetchByIdentifier(moc, @"ICAttachment", identifier);
    }
    if (!attachment) {
        attachment = fetchByIdentifier(moc, @"ICInlineAttachment", identifier);
    }
    Class inlineAttachmentClass = NCClass(@"ICInlineAttachment");
    NSString *objectUTI = NCInstance0(attachment, @selector(typeUTI));
    if ((inlineAttachmentClass && [attachment isKindOfClass:inlineAttachmentClass]) ||
        [objectUTI hasPrefix:@"com.apple.notes.inlinetextattachment."]) {
        failWithCode(
            @"unsupported_attachment",
            @"Generic edit operations cannot replace semantic inline attachments"
        );
    }
    if (!editAttachmentOwnedByNote(attachment, note)) {
        failWithCode(@"selector_conflict", @"attachment is missing, nested, deleted, or owned by another note");
    }
    if (NCResponds(note, @selector(titleSourceAttachment))) {
        id titleSource = NCInstance0(note, @selector(titleSourceAttachment));
        if (managedObjectsRepresentSameRecord(titleSource, attachment)) {
            failWithCode(
                @"protected_attachment",
                @"Cannot replace the note's title-source attachment"
            );
        }
    }
    if (expectedUTI.length && ![objectUTI isEqualToString:expectedUTI]) {
        failWithCode(@"selector_conflict", @"backing attachment UTI no longer matches expectedUti");
    }
    if (!NCResponds(attachment, @selector(markForDeletion))) {
        failWithCode(@"unsupported_attachment", @"attachment cannot be tombstoned safely");
    }
    if (NCResponds(note, @selector(rangeForAttachment:))) {
        NSRange liveRange = ((NSRange (*)(id, SEL, id))objc_msgSend)(
            note, @selector(rangeForAttachment:), attachment);
        NSRange glyphRange = [matches.firstObject[@"range"] rangeValue];
        if (!NSEqualRanges(liveRange, glyphRange)) {
            failWithCode(@"selector_conflict", @"backing attachment range does not match its native glyph");
        }
    }
    NSMutableDictionary *resolved = [matches.firstObject mutableCopy];
    resolved[@"attachment"] = attachment;
    return @[resolved];
}

static NSArray<NSDictionary *> *editResolveSelector(
    NSDictionary *selector,
    id note,
    NSAttributedString *snapshot,
    NSManagedObjectContext *moc,
    BOOL requireGlyphOnlyParagraph
) {
    if (![selector isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"operation selector must be an object");
    }
    NSString *kind = [selector[@"kind"] isKindOfClass:[NSString class]]
        ? selector[@"kind"]
        : nil;
    if ([kind isEqualToString:@"text"]) {
        return editResolveTextSelector(selector, snapshot);
    }
    if ([kind isEqualToString:@"blank"]) {
        return editResolveBlankSelector(selector, snapshot);
    }
    if ([kind isEqualToString:@"styled"]) {
        return editResolveStyledSelector(selector, snapshot);
    }
    if ([kind isEqualToString:@"attachment"]) {
        return editResolveAttachmentSelector(
            selector, note, snapshot, moc, requireGlyphOnlyParagraph
        );
    }
    failWithCode(@"invalid_request", @"selector kind must be text, blank, styled, or attachment");
    return @[];
}

static void editValidateInlineRuns(NSArray *runs, NSString *label, BOOL allowEmpty) {
    if (![runs isKindOfClass:[NSArray class]] || (!allowEmpty && runs.count == 0)) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must be a non-empty array", label]);
    }
    NSUInteger textLength = 0;
    for (id value in runs) {
        if (![value isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ entries must be objects", label]);
        }
        if (value[@"noteLink"] != nil) {
            failWithCode(
                @"invalid_request",
                [NSString stringWithFormat:
                    @"%@ cannot hold a noteLink run; use compose or link --mode note", label]
            );
        }
        NSString *text = [value[@"text"] isKindOfClass:[NSString class]] ? value[@"text"] : nil;
        if (!text) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ entries require text", label]);
        }
        for (NSString *booleanKey in @[
            @"bold", @"italic", @"underline", @"strikethrough",
        ]) {
            id booleanValue = value[booleanKey];
            if (booleanValue != nil && !NCIsJSONBoolean(booleanValue)) {
                failWithCode(
                    @"invalid_request",
                    [NSString stringWithFormat:
                        @"%@ %@ must be a boolean", label, booleanKey]
                );
            }
        }
        if ([text rangeOfString:@"\n"].location != NSNotFound ||
            [text rangeOfString:@"\r"].location != NSNotFound ||
            [text rangeOfString:@"\uFFFC"].location != NSNotFound) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ text cannot contain newlines or attachment glyphs", label]);
        }
        textLength += text.length;
        NSString *highlight = [value[@"highlight"] isKindOfClass:[NSString class]]
            ? value[@"highlight"]
            : nil;
        if (highlight.length && !highlightCodeForColorName(highlight)) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ contains an invalid highlight", label]);
        }
        NSString *color = [value[@"color"] isKindOfClass:[NSString class]]
            ? value[@"color"]
            : nil;
        if (color.length && !colorFromHexString(color)) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ contains an invalid color", label]);
        }
        NSString *link = [value[@"link"] isKindOfClass:[NSString class]]
            ? value[@"link"]
            : nil;
        if (link.length && !NCValidatedExternalURL(link, NO)) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ contains an invalid link", label]);
        }
    }
    if (!allowEmpty && textLength == 0) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ must contain text", label]);
    }
}

static BOOL editBlockIsTextType(NSString *type) {
    // `divider` is deliberately absent: it materializes a divider inline
    // attachment (needs the note), so both callers branch on it explicitly
    // before consulting this list.
    return [@[
        @"title", @"heading", @"subheading", @"body", @"paragraph",
        @"quote", @"code", @"monospaced", @"bulleted", @"dashed",
        @"numbered", @"checklist",
    ] containsObject:type];
}

static BOOL editTitleBlockHasText(NSDictionary *block) {
    NSString *text = [block[@"text"] isKindOfClass:[NSString class]]
        ? block[@"text"]
        : nil;
    if (text.length > 0) {
        return YES;
    }
    NSArray *runs = [block[@"runs"] isKindOfClass:[NSArray class]]
        ? block[@"runs"]
        : nil;
    for (id value in runs) {
        if ([value isKindOfClass:[NSDictionary class]] &&
            [value[@"text"] isKindOfClass:[NSString class]] &&
            [(NSString *)value[@"text"] length] > 0) {
            return YES;
        }
    }
    return NO;
}

static BOOL editBlockCreatesAttachment(NSDictionary *block) {
    NSString *type = [block[@"type"] isKindOfClass:[NSString class]] ? block[@"type"] : @"";
    if ([type isEqualToString:@"attachment"] || [type isEqualToString:@"table"]) {
        return YES;
    }
    if ([type isEqualToString:@"link"]) {
        NSString *mode = [block[@"linkMode"] isKindOfClass:[NSString class]]
            ? block[@"linkMode"]
            : @"rich";
        return [mode isEqualToString:@"rich"];
    }
    return NO;
}

static int editOpenRegularFile(NSString *path, NSString **errorOut) {
    if (![path isKindOfClass:[NSString class]] || !path.length || !path.isAbsolutePath) {
        if (errorOut) {
            *errorOut = @"attachment block requires an absolute file path";
        }
        return -1;
    }
    if ([path hasPrefix:@"/dev/fd/"]) {
        NSString *number = [path substringFromIndex:[@"/dev/fd/" length]];
        NSInteger inherited = number.integerValue;
        NSString *allowed = NSProcessInfo.processInfo.environment[@"NOTESCTL_PRIVATE_CAPABILITY_FDS"];
        BOOL listed = inherited >= 0 && number.length > 0;
        if (listed) {
            listed = [[allowed componentsSeparatedByString:@","] containsObject:number];
        }
        int duplicate = listed ? dup((int)inherited) : -1;
        struct stat inheritedStat;
        if (duplicate < 0 || fstat(duplicate, &inheritedStat) != 0 || !S_ISREG(inheritedStat.st_mode)) {
            if (duplicate >= 0) close(duplicate);
            if (errorOut) *errorOut = @"attachment file capability is invalid";
            return -1;
        }
        if (lseek(duplicate, 0, SEEK_SET) < 0) {
            close(duplicate);
            if (errorOut) *errorOut = @"attachment file capability is not seekable";
            return -1;
        }
        return duplicate;
    }
    struct stat linkStat;
    if (lstat(path.fileSystemRepresentation, &linkStat) != 0) {
        if (errorOut) {
            *errorOut = @"attachment file does not exist or cannot be inspected";
        }
        return -1;
    }
    if (S_ISLNK(linkStat.st_mode)) {
        if (errorOut) {
            *errorOut = @"attachment file must not be a symbolic link";
        }
        return -1;
    }
    int descriptor = open(path.fileSystemRepresentation, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (descriptor < 0) {
        if (errorOut) {
            *errorOut = @"attachment file could not be opened safely";
        }
        return -1;
    }
    struct stat openedStat;
    if (fstat(descriptor, &openedStat) != 0 || !S_ISREG(openedStat.st_mode) ||
        openedStat.st_dev != linkStat.st_dev || openedStat.st_ino != linkStat.st_ino) {
        close(descriptor);
        if (errorOut) {
            *errorOut = @"attachment path changed or is not a regular file";
        }
        return -1;
    }
    return descriptor;
}

static NSString *editCreateStagingDirectory(NSString **errorOut) {
    NSString *base = NSTemporaryDirectory();
    if (![base isKindOfClass:[NSString class]] || !base.length) {
        if (errorOut) {
            *errorOut = @"Could not resolve a private staging root";
        }
        return nil;
    }
    NSString *templatePath = [base stringByAppendingPathComponent:@"notesctl-edit-XXXXXX"];
    char *templateBytes = strdup(templatePath.fileSystemRepresentation);
    if (!templateBytes) {
        if (errorOut) {
            *errorOut = @"Could not allocate a staging path";
        }
        return nil;
    }
    char *createdBytes = mkdtemp(templateBytes);
    NSString *created = createdBytes
        ? [[NSFileManager defaultManager]
            stringWithFileSystemRepresentation:createdBytes
                                        length:strlen(createdBytes)]
        : nil;
    free(templateBytes);
    if (!created.length || chmod(created.fileSystemRepresentation, 0700) != 0) {
        if (created.length) {
            [[NSFileManager defaultManager] removeItemAtPath:created error:nil];
        }
        if (errorOut) {
            *errorOut = @"Could not create a private attachment staging directory";
        }
        return nil;
    }
    return created;
}

static BOOL editRemoveStagingDirectory(NSString *path, NSString **errorOut) {
    if (!path.length) {
        return YES;
    }
    NSError *error = nil;
    BOOL removed = [[NSFileManager defaultManager] removeItemAtPath:path error:&error];
    if (!removed && errorOut) {
        *errorOut = error.localizedDescription ?: @"Could not remove attachment staging directory";
    }
    return removed;
}

static NSString *editDigestBytes(const unsigned char *digest, NSUInteger length) {
    NSMutableString *hex = [NSMutableString stringWithCapacity:length * 2];
    for (NSUInteger index = 0; index < length; index++) {
        [hex appendFormat:@"%02x", digest[index]];
    }
    return [@"sha256:" stringByAppendingString:hex];
}

static NSDictionary *editCopyDescriptorToStage(
    int sourceDescriptor,
    NSString *stagingDirectory,
    NSString *extension,
    NSString **errorOut
) {
    if (sourceDescriptor < 0 || !stagingDirectory.length) {
        if (errorOut) {
            *errorOut = @"Attachment staging was not initialized";
        }
        return nil;
    }
    NSString *safeExtension = [extension isKindOfClass:[NSString class]]
        ? extension.lowercaseString
        : @"";
    NSCharacterSet *unsafeExtension = [[NSCharacterSet alphanumericCharacterSet] invertedSet];
    if (!safeExtension.length || safeExtension.length > 32 ||
        [safeExtension rangeOfCharacterFromSet:unsafeExtension].location != NSNotFound) {
        safeExtension = @"data";
    }
    NSString *stageName = [NSString stringWithFormat:
        @"payload-%@.%@", NSUUID.UUID.UUIDString, safeExtension];
    NSString *stagePath = [stagingDirectory stringByAppendingPathComponent:stageName];
    int outputDescriptor = open(
        stagePath.fileSystemRepresentation,
        O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW,
        0600
    );
    if (outputDescriptor < 0) {
        if (errorOut) {
            *errorOut = @"Could not create a private staged attachment file";
        }
        return nil;
    }
    if (lseek(sourceDescriptor, 0, SEEK_SET) < 0) {
        close(outputDescriptor);
        unlink(stagePath.fileSystemRepresentation);
        if (errorOut) {
            *errorOut = @"Could not seek the validated attachment source";
        }
        return nil;
    }

    CC_SHA256_CTX sha;
    CC_SHA256_Init(&sha);
    unsigned long long total = 0;
    BOOL copied = YES;
    unsigned char buffer[65536];
    while (copied) {
        ssize_t readCount = read(sourceDescriptor, buffer, sizeof(buffer));
        if (readCount == 0) {
            break;
        }
        if (readCount < 0) {
            if (errno == EINTR) {
                continue;
            }
            copied = NO;
            break;
        }
        CC_SHA256_Update(&sha, buffer, (CC_LONG)readCount);
        total += (unsigned long long)readCount;
        ssize_t written = 0;
        while (written < readCount) {
            ssize_t writeCount = write(
                outputDescriptor,
                buffer + written,
                (size_t)(readCount - written)
            );
            if (writeCount < 0 && errno == EINTR) {
                continue;
            }
            if (writeCount <= 0) {
                copied = NO;
                break;
            }
            written += writeCount;
        }
    }
    if (copied && fsync(outputDescriptor) != 0) {
        copied = NO;
    }
    if (close(outputDescriptor) != 0) {
        copied = NO;
    }
    if (!copied) {
        unlink(stagePath.fileSystemRepresentation);
        if (errorOut) {
            *errorOut = @"Could not copy the validated attachment into private staging";
        }
        return nil;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &sha);
    return @{
        @"stagingPath": stagePath,
        @"expectedSize": @(total),
        @"expectedSha256": editDigestBytes(digest, CC_SHA256_DIGEST_LENGTH),
    };
}

static NSString *editContentTypeIdentifier(NSString *path) {
    if (!path.length) {
        return nil;
    }
    id contentType = nil;
    NSError *error = nil;
    BOOL resolved = [[NSURL fileURLWithPath:path]
        getResourceValue:&contentType
                  forKey:NSURLContentTypeKey
                   error:&error];
    if (!resolved || error) {
        return nil;
    }
    id identifier = editValueForKey(contentType, @"identifier");
    return [identifier isKindOfClass:[NSString class]] && [identifier length]
        ? identifier
        : nil;
}

/// The name Notes will store: it drops characters such as " : ? * % and a leading dot.
static NSString *storedAttachmentFilename(NSString *filename) {
    SEL sanitize = NSSelectorFromString(@"ic_sanitizedFilenameString");
    NSString *previous = nil;
    while ([filename respondsToSelector:sanitize] && ![filename isEqualToString:previous]) {
        previous = filename;
        filename = NCInstance0(filename, sanitize);
    }
    return filename;
}

static NSDictionary *editStageAttachmentFile(
    NSDictionary *block,
    NSString *sourcePath,
    int sourceDescriptor,
    NSString **stagingDirectoryInOut,
    NSString **errorOut
) {
    NSString *requestedFilename = [block[@"filename"] isKindOfClass:[NSString class]]
        ? block[@"filename"]
        : nil;
    NSString *filename = requestedFilename.length
        ? requestedFilename
        : sourcePath.lastPathComponent;
    if (!isLiteralPathComponent(filename) ||
        [filename lengthOfBytesUsingEncoding:NSUTF8StringEncoding] > 255) {
        if (errorOut) {
            *errorOut = @"attachment filename must be one safe path component";
        }
        return nil;
    }
    filename = storedAttachmentFilename(filename);
    if (!filename.length) {
        if (errorOut) {
            *errorOut = @"Notes allows none of the characters in this attachment filename";
        }
        return nil;
    }
    NSString *extension = filename.pathExtension.length
        ? filename.pathExtension
        : sourcePath.pathExtension;
    if (!(*stagingDirectoryInOut).length) {
        *stagingDirectoryInOut = editCreateStagingDirectory(errorOut);
        if (!(*stagingDirectoryInOut).length) {
            return nil;
        }
    }
    NSDictionary *copy = editCopyDescriptorToStage(
        sourceDescriptor, *stagingDirectoryInOut, extension, errorOut
    );
    if (!copy) {
        return nil;
    }
    NSString *expectedUTI = editContentTypeIdentifier(copy[@"stagingPath"]);
    NSString *requestedUTI = [block[@"uti"] isKindOfClass:[NSString class]]
        ? block[@"uti"]
        : nil;
    if (!expectedUTI.length) {
        expectedUTI = requestedUTI;
    }
    if (!expectedUTI.length ||
        (requestedUTI.length && ![requestedUTI isEqualToString:expectedUTI])) {
        unlink([copy[@"stagingPath"] fileSystemRepresentation]);
        if (errorOut) {
            *errorOut = requestedUTI.length
                ? @"attachment uti does not match the staged file type"
                : @"Could not determine the staged attachment UTI";
        }
        return nil;
    }
    NSMutableDictionary *result = [copy mutableCopy];
    result[@"expectedFilename"] = filename;
    result[@"expectedUti"] = expectedUTI;
    result[@"stagingDirectory"] = *stagingDirectoryInOut;
    return result;
}

static void editValidateTextBlock(NSDictionary *block, NSString *type) {
    if ([type isEqualToString:@"divider"]) {
        return;
    }
    BOOL listType = [@[@"bulleted", @"dashed", @"numbered", @"checklist"] containsObject:type];
    if (listType) {
        NSArray *items = [block[@"items"] isKindOfClass:[NSArray class]] ? block[@"items"] : nil;
        if (!items.count) {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ block requires non-empty items", type]);
        }
        // One item is one paragraph, as for text blocks: a CR splits it and a
        // stray U+FFFC would pose as an attachment glyph.
        NSCharacterSet *itemBreaks = [NSCharacterSet characterSetWithCharactersInString:@"\n\r\uFFFC"];
        for (id item in items) {
            if ([item isKindOfClass:[NSString class]]) {
                if ([(NSString *)item rangeOfCharacterFromSet:itemBreaks].location != NSNotFound) {
                    failWithCode(@"invalid_request", @"list item text cannot contain newlines or attachment glyphs");
                }
                continue;
            }
            if (![item isKindOfClass:[NSDictionary class]] ||
                ![item[@"text"] isKindOfClass:[NSString class]]) {
                failWithCode(@"invalid_request", @"list items must be strings or objects with text");
            }
            if ([(NSString *)item[@"text"] rangeOfCharacterFromSet:itemBreaks].location != NSNotFound) {
                failWithCode(@"invalid_request", @"list item text cannot contain newlines or attachment glyphs");
            }
            if (item[@"runs"] != nil) {
                editValidateInlineRuns(item[@"runs"], @"list item runs", NO);
            }
        }
        id checked = block[@"checked"];
        if (checked != nil && checked != [NSNull null]) {
            if (![checked isKindOfClass:[NSArray class]] ||
                ([(NSArray *)checked count] != 0 && [(NSArray *)checked count] != items.count)) {
                failWithCode(@"invalid_request", @"checked must be empty or match the checklist item count");
            }
            for (id value in (NSArray *)checked) {
                if (![value isKindOfClass:[NSNumber class]] ||
                    CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()) {
                    failWithCode(@"invalid_request", @"checked must contain only booleans");
                }
            }
        }
        return;
    }
    BOOL hasText = [block[@"text"] isKindOfClass:[NSString class]];
    BOOL hasRuns = [block[@"runs"] isKindOfClass:[NSArray class]];
    if (hasText == hasRuns) {
        failWithCode(@"invalid_request", [NSString stringWithFormat:@"%@ block requires exactly one of text or runs", type]);
    }
    if (hasText) {
        NSString *text = block[@"text"];
        if ([text rangeOfString:@"\n"].location != NSNotFound ||
            [text rangeOfString:@"\r"].location != NSNotFound ||
            [text rangeOfString:@"\uFFFC"].location != NSNotFound) {
            failWithCode(@"invalid_request", @"text block content cannot contain newlines or attachment glyphs");
        }
    } else {
        editValidateInlineRuns(block[@"runs"], @"block runs", NO);
    }
}

static NSUInteger editValidateBlocks(NSArray *blocks) {
    if (![blocks isKindOfClass:[NSArray class]]) {
        failWithCode(@"invalid_request", @"replacement blocks must be an array");
    }
    NSUInteger attachmentCount = 0;
    for (id value in blocks) {
        if (![value isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_request", @"replacement block entries must be objects");
        }
        NSDictionary *block = value;
        NSString *type = [block[@"type"] isKindOfClass:[NSString class]] ? block[@"type"] : nil;
        if (!type.length) {
            failWithCode(@"invalid_request", @"replacement block requires type");
        }
        if ([type isEqualToString:@"divider"]) {
            // Type-only block; materialized at apply time as a divider inline
            // attachment (or a blank line where the factory is unavailable).
            continue;
        }
        if (editBlockIsTextType(type)) {
            editValidateTextBlock(block, type);
            NSMutableArray<NSString *> *warnings = [NSMutableArray array];
            BOOL handled = NO;
            (void)attributedForTextBlock(type, block, YES, &handled, warnings);
            if (!handled || warnings.count) {
                failWithCode(@"invalid_request", warnings.firstObject ?: @"invalid text block");
            }
            continue;
        }
        if ([type isEqualToString:@"link"]) {
            NSString *urlString = [block[@"url"] isKindOfClass:[NSString class]] ? block[@"url"] : nil;
            NSString *mode = [block[@"linkMode"] isKindOfClass:[NSString class]]
                ? block[@"linkMode"]
                : @"rich";
            NSURL *url = NCValidatedExternalURL(urlString, [mode isEqualToString:@"rich"]);
            if (!url || ![@[@"rich", @"raw", @"hyperlink"] containsObject:mode]) {
                failWithCode(@"invalid_request", @"link block requires a valid url and linkMode");
            }
            if ([mode isEqualToString:@"hyperlink"] &&
                ![block[@"text"] isKindOfClass:[NSString class]]) {
                failWithCode(@"invalid_request", @"hyperlink block requires text");
            }
        } else if ([type isEqualToString:@"attachment"]) {
            NSString *file = [block[@"file"] isKindOfClass:[NSString class]]
                ? [block[@"file"] stringByExpandingTildeInPath]
                : nil;
            NSString *fileError = nil;
            int descriptor = editOpenRegularFile(file, &fileError);
            if (descriptor < 0) {
                failWithCode(@"invalid_request", fileError ?: @"attachment file is unsafe");
            }
            close(descriptor);
            if (block[@"pasteboard"] != nil || block[@"fromPasteboard"] != nil) {
                failWithCode(@"invalid_request", @"edit attachment blocks do not accept pasteboard input");
            }
        } else if ([type isEqualToString:@"table"]) {
            NSString *rowsError = nil;
            if (!normalizedTableRows(block[@"rows"], &rowsError)) {
                failWithCode(@"invalid_request", rowsError ?: @"invalid table rows");
            }
        } else {
            failWithCode(@"invalid_request", [NSString stringWithFormat:@"unsupported replacement block type '%@'", type]);
        }
        if (editBlockCreatesAttachment(block)) {
            attachmentCount += 1;
        }
    }
    return attachmentCount;
}

static NSDictionary *editValidateReplacement(NSDictionary *replacement) {
    if (![replacement isKindOfClass:[NSDictionary class]]) {
        failWithCode(@"invalid_request", @"operation replacement must be an object");
    }
    editRejectUnknownKeys(
        replacement,
        [NSSet setWithArray:@[@"text", @"runs", @"blocks"]],
        @"operation replacement"
    );
    BOOL hasText = replacement[@"text"] != nil;
    BOOL hasRuns = replacement[@"runs"] != nil;
    BOOL hasBlocks = replacement[@"blocks"] != nil;
    if ((NSUInteger)hasText + (NSUInteger)hasRuns + (NSUInteger)hasBlocks != 1) {
        failWithCode(@"invalid_request", @"replacement requires exactly one of text, runs, or blocks");
    }
    if (hasText) {
        NSString *text = [replacement[@"text"] isKindOfClass:[NSString class]]
            ? replacement[@"text"]
            : nil;
        if (!text) {
            failWithCode(@"invalid_request", @"replacement text must be a string");
        }
        if ([text rangeOfString:@"\n"].location != NSNotFound ||
            [text rangeOfString:@"\r"].location != NSNotFound ||
            [text rangeOfString:@"\uFFFC"].location != NSNotFound) {
            failWithCode(@"invalid_request", @"replacement text cannot contain newlines or attachment glyphs");
        }
        return @{ @"kind": @"text", @"value": text, @"attachmentCount": @0 };
    }
    if (hasRuns) {
        editValidateInlineRuns(replacement[@"runs"], @"replacement runs", NO);
        NSMutableArray<NSString *> *warnings = [NSMutableArray array];
        NSAttributedString *inlineText = inlineAttributedForBlock(nil, replacement[@"runs"], warnings);
        if (!inlineText.length || warnings.count) {
            failWithCode(@"invalid_request", warnings.firstObject ?: @"replacement runs produced no text");
        }
        return @{
            @"kind": @"runs",
            @"value": replacement[@"runs"],
            @"inline": inlineText,
            @"attachmentCount": @0,
        };
    }
    NSArray *blocks = [replacement[@"blocks"] isKindOfClass:[NSArray class]]
        ? replacement[@"blocks"]
        : nil;
    if (!blocks) {
        failWithCode(@"invalid_request", @"replacement blocks must be an array");
    }
    NSUInteger attachmentCount = editValidateBlocks(blocks);
    // Dividers create an ICInlineAttachment (not an ICAttachment, so they stay
    // out of the attachment counters) but still mutate the store, so their
    // preparation must wait for the materialization pass.
    BOOL hasDivider = NO;
    for (NSDictionary *block in blocks) {
        if ([block isKindOfClass:[NSDictionary class]] &&
            [block[@"type"] isKindOfClass:[NSString class]] &&
            [block[@"type"] isEqualToString:@"divider"]) {
            hasDivider = YES;
            break;
        }
    }
    return @{
        @"kind": @"blocks",
        @"value": blocks,
        @"attachmentCount": @(attachmentCount),
        @"requiresMaterialization": @(attachmentCount > 0 || hasDivider),
    };
}

static void editRequireBlockCapabilities(NSArray *blocks, id note) {
    for (NSDictionary *block in blocks) {
        NSString *type = block[@"type"];
        if ([type isEqualToString:@"link"]) {
            NSString *mode = [block[@"linkMode"] isKindOfClass:[NSString class]]
                ? block[@"linkMode"]
                : @"rich";
            if ([mode isEqualToString:@"rich"] &&
                !NCResponds(note, @selector(addURLAttachmentWithURL:))) {
                failWithCode(@"unsupported_block", @"Rich-link attachments are unavailable in this process");
            }
        } else if ([type isEqualToString:@"attachment"]) {
            if (!NCResponds(note, @selector(addAttachmentWithUTI:data:filename:updateFileBasedAttributes:analytics:regulatoryLogging:)) &&
                !NCResponds(note, @selector(addAttachmentWithUTI:data:filename:))) {
                failWithCode(@"unsupported_block", @"File attachments are unavailable in this process");
            }
        } else if ([type isEqualToString:@"table"] &&
                   !NCResponds(note, @selector(addTableAttachment))) {
            failWithCode(@"unsupported_block", @"Table attachments are unavailable in this process");
        }
    }
}

static NSDictionary *editUniformAttributes(
    NSAttributedString *snapshot,
    NSDictionary *target,
    BOOL forPlainText
) {
    NSRange range = [target[@"range"] rangeValue];
    if (!range.length || range.location == NSNotFound || NSMaxRange(range) > snapshot.length) {
        failWithCode(@"selector_conflict", @"selected range is no longer valid");
    }
    if (!forPlainText) {
        __block id paragraphStyle = nil;
        __block id canonicalStyle = nil;
        __block BOOL sawStyle = NO;
        __block BOOL uniformStyle = YES;
        [snapshot enumerateAttribute:kTTStyleAttribute
                             inRange:range
                             options:0
                          usingBlock:^(id value, __unused NSRange effectiveRange, __unused BOOL *stop) {
            id canonical = value ? jsonSafeAttributeValue(value) : [NSNull null];
            if (!sawStyle) {
                paragraphStyle = value;
                canonicalStyle = canonical;
                sawStyle = YES;
            } else if (![canonicalStyle isEqual:canonical]) {
                uniformStyle = NO;
            }
        }];
        if (!uniformStyle) {
            failWithCode(
                @"incompatible_attributes",
                @"Explicit runs require one uniform paragraph style and paragraph identity"
            );
        }
        return paragraphStyle ? @{ kTTStyleAttribute: paragraphStyle } : @{};
    }
    NSRange effective = NSMakeRange(NSNotFound, 0);
    NSDictionary *attributes = [snapshot attributesAtIndex:range.location
                                     longestEffectiveRange:&effective
                                                   inRange:range];
    if (!NSEqualRanges(effective, range)) {
        failWithCode(
            @"incompatible_attributes",
            @"Plain-text replacement requires one uniform native attribute signature"
        );
    }
    NSMutableDictionary *preserved = [attributes mutableCopy] ?: [NSMutableDictionary dictionary];
    if ([target[@"kind"] isEqualToString:@"attachment"]) {
        // The old NSAttachment points at the object being tombstoned. Text may
        // retain its paragraph identity, but never the displaced attachment.
        [preserved removeObjectForKey:@"NSAttachment"];
        [preserved removeObjectForKey:@"TTTimestamp"];
    }
    return preserved;
}

static id editCreateStagedFileAttachment(
    id note,
    NSDictionary *expectation,
    NSMutableArray<NSString *> *warnings
) {
    NSString *stagingPath = expectation[@"stagingPath"];
    NSString *filename = expectation[@"expectedFilename"];
    NSString *uti = expectation[@"expectedUti"];
    NSError *dataError = nil;
    NSData *data = [[NSData alloc]
        initWithContentsOfFile:stagingPath
                      options:NSDataReadingMappedIfSafe
                        error:&dataError];
    if (!data ||
        data.length != [expectation[@"expectedSize"] unsignedLongLongValue]) {
        [warnings addObject:
            dataError.localizedDescription ?: @"Could not map the staged attachment bytes"];
        return nil;
    }
    id attachment = nil;
    BOOL beganEditing = NO;
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        beganEditing = YES;
        attachment = NCCreateDataAttachment(note, uti, data, filename);
    } @catch (NSException *exception) {
        [warnings addObject:
            exception.reason ?: @"Native staged attachment creation failed"];
        attachment = nil;
    } @finally {
        endEditingIfBegun(note, beganEditing);
    }
    if (!attachment && warnings.count == 0) {
        [warnings addObject:@"Native staged attachment creation is unavailable"];
    }
    return attachment;
}

static NSDictionary *editBuildBlocks(
    NSArray *blocks,
    id note,
    BOOL createAttachments,
    NSString **stagingDirectoryInOut,
    NSString **errorOut
) {
    NSMutableAttributedString *result = [[NSMutableAttributedString alloc] init];
    NSMutableArray *attachments = [NSMutableArray array];
    NSMutableArray *linkAttachments = [NSMutableArray array];
    NSMutableArray<NSURL *> *linkURLs = [NSMutableArray array];
    NSMutableArray<NSDictionary *> *fileExpectations = [NSMutableArray array];

    for (NSUInteger blockIndex = 0; blockIndex < blocks.count; blockIndex++) {
        NSDictionary *block = blocks[blockIndex];
        NSString *type = block[@"type"];
        if (blockIndex > 0) {
            [result appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
        }

        if ([type isEqualToString:@"divider"]) {
            if (!createAttachments) {
                // Validation pass: stand in with a blank paragraph; the real
                // inline attachment is only created at materialization time.
                // (editValidateReplacement marks divider-bearing block arrays
                // requiresMaterialization, so this pass's result is never the
                // one that gets applied.)
                continue;
            }
            // Unlike compose, an edit is transactional: degrading the divider
            // to a blank line here would silently apply the wrong content, so
            // a missing factory fails the operation instead.
            NSMutableArray<NSString *> *warnings = [NSMutableArray array];
            NSAttributedString *dividerContent = dividerAttributedStringForNote(note, warnings);
            if (warnings.count) {
                if (errorOut) {
                    *errorOut = warnings.firstObject;
                }
                return nil;
            }
            [result appendAttributedString:dividerContent];
            continue;
        }

        if (editBlockIsTextType(type)) {
            NSMutableArray<NSString *> *warnings = [NSMutableArray array];
            BOOL handled = NO;
            NSAttributedString *text = attributedForTextBlock(
                type, block, YES, &handled, warnings
            );
            if (!handled || warnings.count) {
                if (errorOut) {
                    *errorOut = warnings.firstObject ?: @"Could not build text block";
                }
                return nil;
            }
            if (text.length) {
                [result appendAttributedString:text];
            }
            continue;
        }

        if ([type isEqualToString:@"link"]) {
            NSString *mode = [block[@"linkMode"] isKindOfClass:[NSString class]]
                ? block[@"linkMode"]
                : @"rich";
            if (![mode isEqualToString:@"rich"]) {
                NSString *urlString = block[@"url"];
                NSURL *url = [NSURL URLWithString:urlString];
                NSString *displayText = [mode isEqualToString:@"hyperlink"]
                    ? block[@"text"]
                    : urlString;
                NSAttributedString *linkText = bodyLinkAttributedString(displayText, url);
                if (!linkText.length) {
                    if (errorOut) {
                        *errorOut = @"Could not build inline link block";
                    }
                    return nil;
                }
                [result appendAttributedString:linkText];
                continue;
            }
        }

        if (!createAttachments) {
            if (errorOut) {
                *errorOut = @"Attachment block requires materialization";
            }
            return nil;
        }
        NSMutableArray<NSString *> *warnings = [NSMutableArray array];
        NSURL *linkURL = nil;
        NSDictionary *materializationBlock = block;
        NSDictionary *fileExpectation = nil;
        if ([type isEqualToString:@"attachment"]) {
            NSString *sourcePath = [block[@"file"] stringByExpandingTildeInPath];
            NSString *sourceError = nil;
            int sourceDescriptor = editOpenRegularFile(sourcePath, &sourceError);
            if (sourceDescriptor < 0) {
                if (errorOut) {
                    *errorOut = sourceError ?: @"Attachment source changed before materialization";
                }
                return nil;
            }
            fileExpectation = editStageAttachmentFile(
                block,
                sourcePath,
                sourceDescriptor,
                stagingDirectoryInOut,
                &sourceError
            );
            close(sourceDescriptor);
            if (!fileExpectation) {
                if (errorOut) {
                    *errorOut = sourceError ?: @"Could not stage the validated attachment";
                }
                return nil;
            }
        }
        id attachment = fileExpectation
            ? editCreateStagedFileAttachment(note, fileExpectation, warnings)
            : composeCreateAttachment(
                type,
                materializationBlock,
                note,
                &linkURL,
                warnings,
                NULL,
                NULL,
                NULL
            );
        if (!attachment || warnings.count) {
            if (errorOut) {
                *errorOut = warnings.firstObject ?: [NSString stringWithFormat:@"Could not create %@ block", type];
            }
            return nil;
        }
        if (!editAttachmentOwnedByNote(attachment, note)) {
            if (errorOut) {
                *errorOut = @"New attachment is not owned by the target note";
            }
            return nil;
        }
        NSAttributedString *glyph = attachmentGlyphAttributedString(attachment);
        if (!glyph.length || !objectIdentifier(attachment).length) {
            if (errorOut) {
                *errorOut = @"New attachment has no stable native glyph or identifier";
            }
            return nil;
        }
        [result appendAttributedString:glyph];
        [attachments addObject:attachment];
        if (fileExpectation) {
            NSMutableDictionary *identifiedExpectation = [fileExpectation mutableCopy];
            identifiedExpectation[@"identifier"] = objectIdentifier(attachment);
            [fileExpectations addObject:identifiedExpectation];
        }
        if (linkURL) {
            [linkAttachments addObject:attachment];
            [linkURLs addObject:linkURL];
        }
    }
    extendParagraphStylesOverTerminators(result);
    return @{
        @"attributed": result,
        @"attachments": attachments,
        @"linkAttachments": linkAttachments,
        @"linkURLs": linkURLs,
        @"fileExpectations": fileExpectations,
    };
}

static NSDictionary *editPrepareTargetReplacement(
    NSDictionary *replacement,
    NSDictionary *target,
    NSAttributedString *snapshot,
    id note,
    BOOL createAttachments,
    NSString **stagingDirectoryInOut,
    NSString **errorOut
) {
    NSString *kind = replacement[@"kind"];
    if ([kind isEqualToString:@"text"]) {
        NSDictionary *attributes = editUniformAttributes(snapshot, target, YES);
        NSAttributedString *attributed = [[NSAttributedString alloc]
            initWithString:replacement[@"value"]
            attributes:attributes];
        return @{
            @"attributed": attributed,
            @"attachments": @[],
            @"linkAttachments": @[],
            @"linkURLs": @[],
            @"fileExpectations": @[],
        };
    }
    if ([kind isEqualToString:@"runs"]) {
        NSDictionary *paragraphAttributes = editUniformAttributes(snapshot, target, NO);
        NSMutableAttributedString *attributed = [replacement[@"inline"] mutableCopy];
        id style = paragraphAttributes[kTTStyleAttribute];
        if (style && attributed.length) {
            [attributed addAttribute:kTTStyleAttribute
                               value:style
                               range:NSMakeRange(0, attributed.length)];
        }
        return @{
            @"attributed": attributed,
            @"attachments": @[],
            @"linkAttachments": @[],
            @"linkURLs": @[],
            @"fileExpectations": @[],
        };
    }
    NSDictionary *built = editBuildBlocks(
        replacement[@"value"],
        note,
        createAttachments,
        stagingDirectoryInOut,
        errorOut
    );
    if (!built) {
        return built;
    }
    if ([target[@"blockRebuildsTerminator"] boolValue]) {
        NSMutableDictionary *wrapped = [built mutableCopy];
        NSMutableAttributedString *content = [built[@"attributed"] mutableCopy]
            ?: [[NSMutableAttributedString alloc] init];
        // The target range consumed the old paragraph terminator. A non-empty
        // block replacement must put back a terminator with the last new
        // block's style; an empty block array intentionally removes the row.
        if (content.length > 0) {
            [content appendAttributedString:
                [[NSAttributedString alloc] initWithString:@"\n"]];
            extendParagraphStylesOverTerminators(content);
        }
        wrapped[@"attributed"] = content;
        return wrapped;
    }
    if (![target[@"kind"] isEqualToString:@"insert"]) {
        return built;
    }
    // An insert writes through a zero-length range, so the built paragraphs
    // have to carry their own separator: a trailing terminator when the anchor
    // already has one (styled by widening, so the last inserted block keeps its
    // own style), or a leading one carrying the anchor's style when the anchor
    // ends the note.
    NSMutableAttributedString *content = [built[@"attributed"] mutableCopy]
        ?: [[NSMutableAttributedString alloc] init];
    if ([target[@"insertNeedsTerminator"] boolValue]) {
        [content appendAttributedString:[[NSAttributedString alloc] initWithString:@"\n"]];
        extendParagraphStylesOverTerminators(content);
    } else {
        id separatorStyle = target[@"insertSeparatorStyle"];
        NSAttributedString *separator = separatorStyle
            ? [[NSAttributedString alloc] initWithString:@"\n"
                                              attributes:@{ kTTStyleAttribute: separatorStyle }]
            : [[NSAttributedString alloc] initWithString:@"\n"];
        [content insertAttributedString:separator atIndex:0];
    }
    NSMutableDictionary *wrapped = [built mutableCopy];
    wrapped[@"attributed"] = content;
    return wrapped;
}

static NSComparisonResult editCompareTargetsAscending(id left, id right, __unused void *context) {
    NSRange a = [left[@"range"] rangeValue];
    NSRange b = [right[@"range"] rangeValue];
    if (a.location < b.location) {
        return NSOrderedAscending;
    }
    if (a.location > b.location) {
        return NSOrderedDescending;
    }
    if (a.length < b.length) {
        return NSOrderedAscending;
    }
    if (a.length > b.length) {
        return NSOrderedDescending;
    }
    return NSOrderedSame;
}

static NSArray<NSMutableDictionary *> *editTargetsDescending(
    NSArray<NSMutableDictionary *> *targets
) {
    return [[targets sortedArrayUsingFunction:editCompareTargetsAscending context:NULL]
        reverseObjectEnumerator].allObjects;
}

static void editRejectOverlappingTargets(NSArray<NSMutableDictionary *> *targets) {
    NSArray *ordered = [targets sortedArrayUsingFunction:editCompareTargetsAscending context:NULL];
    NSRange previous = NSMakeRange(NSNotFound, 0);
    BOOL previousWasInsert = NO;
    for (NSDictionary *target in ordered) {
        NSRange range = [target[@"range"] rangeValue];
        BOOL isInsert = [target[@"kind"] isEqualToString:@"insert"];
        if (previous.location != NSNotFound && range.location < NSMaxRange(previous)) {
            failWithCode(@"overlapping_operations", @"Edit operations resolve to overlapping native ranges");
        }
        // Two zero-length inserts at one point do not "overlap" by range, but
        // their order in the note would be decided by plan order rather than by
        // anything the caller wrote down.
        if (isInsert && previousWasInsert && range.location == previous.location) {
            failWithCode(@"overlapping_operations", @"Edit operations insert at the same point twice");
        }
        previous = range;
        previousWasInsert = isInsert;
    }
}

static NSMutableAttributedString *editExpectedSnapshot(
    NSAttributedString *snapshot,
    NSArray<NSMutableDictionary *> *targets
) {
    NSMutableAttributedString *expected = [snapshot mutableCopy];
    for (NSDictionary *target in editTargetsDescending(targets)) {
        NSRange range = [target[@"range"] rangeValue];
        NSAttributedString *replacement = target[@"prepared"][@"attributed"];
        [expected replaceCharactersInRange:range
                      withAttributedString:replacement ?: [[NSAttributedString alloc] initWithString:@""]];
    }
    return expected;
}

static void editRegenerateNote(id note) {
    if (NCResponds(note, @selector(regenerateTitle:snippet:isNewNote:))) {
        ((void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend)(
            note, @selector(regenerateTitle:snippet:isNewNote:), YES, YES, NO);
    }
}

static void editCleanupInsertedObjects(NSManagedObjectContext *moc) {
    NSArray *inserted = moc.insertedObjects.allObjects;
    for (id object in [inserted reverseObjectEnumerator]) {
        @try {
            if (NCResponds(object, @selector(deleteAttachmentPreviewImages))) {
                NCInstanceVoid0(object, @selector(deleteAttachmentPreviewImages));
            }
            if (NCResponds(object, @selector(removeTemporaryPaperBundle))) {
                NCInstanceVoid0(object, @selector(removeTemporaryPaperBundle));
            }
            if (NCResponds(object, @selector(deleteExportableMedia))) {
                NCInstanceVoid0(object, @selector(deleteExportableMedia));
            }
        } @catch (__unused NSException *exception) {
        }
    }
}

static void editRollbackAndFail(
    NSManagedObjectContext *moc,
    id note,
    BOOL editing,
    NSString *stagingDirectory,
    NSString *code,
    NSString *message
) {
    @try {
        if (editing) {
            NCInstanceVoid0(note, @selector(endEditing));
        }
    } @catch (__unused NSException *exception) {
    }
    @try {
        editCleanupInsertedObjects(moc);
        [moc rollback];
    } @catch (__unused NSException *exception) {
    }
    editRemoveStagingDirectory(stagingDirectory, nil);
    failWithCode(code ?: @"edit_failed", message ?: @"Edit failed before save");
}

static BOOL editSaveOnce(NSManagedObjectContext *moc, NSError **errorOut) {
    if (!validatedPrivateStoreIsUnchanged()) {
        if (errorOut) {
            *errorOut = [NSError errorWithDomain:@"notesctl.edit"
                                             code:1
                                         userInfo:@{
                NSLocalizedDescriptionKey: @"Store changed before edit save",
            }];
        }
        return NO;
    }
    if (gScopeGuardActive) {
        scopeEnlistGuardObjectsForSave(moc);
    }
    id previousPolicy = moc.mergePolicy;
    moc.mergePolicy = NSErrorMergePolicy;
    NSError *error = nil;
    BOOL saved = commitContext(moc, &error);
    moc.mergePolicy = previousPolicy;
    if (!saved && errorOut) {
        *errorOut = error;
    }
    return saved;
}

static void editFailAfterCommit(
    NSString *message,
    NSString *identifier,
    NSString *revisionBefore
) {
    output(@{
        @"status": @"error",
        @"code": @"verification_failed",
        @"message": message ?: @"Edit verification failed after save",
        @"identifier": identifier ?: @"",
        @"revisionBefore": revisionBefore ?: [NSNull null],
        @"committed": @YES,
        @"indeterminate": @YES,
    });
    exit(1);
}

static NSUInteger editGlyphCount(
    NSAttributedString *snapshot,
    NSString *identifier,
    NSString *expectedUTI
) {
    __block NSUInteger count = 0;
    if (!snapshot.length) {
        return 0;
    }
    [snapshot enumerateAttribute:@"NSAttachment"
                         inRange:NSMakeRange(0, snapshot.length)
                         options:0
                      usingBlock:^(id value, __unused NSRange range, __unused BOOL *stop) {
        NSString *foundIdentifier = attachmentIdentifierFromTTAttachment(value);
        NSString *foundUTI = attachmentUTIFromTTAttachment(value);
        if ([foundIdentifier isEqualToString:identifier] &&
            (!expectedUTI.length || [foundUTI isEqualToString:expectedUTI])) {
            count += 1;
        }
    }];
    return count;
}

static NSDictionary *editDigestRegularFilePath(NSString *path) {
    NSString *openError = nil;
    int descriptor = editOpenRegularFile(path, &openError);
    if (descriptor < 0) {
        return nil;
    }
    CC_SHA256_CTX sha;
    CC_SHA256_Init(&sha);
    unsigned long long total = 0;
    BOOL readSucceeded = YES;
    unsigned char buffer[65536];
    while (YES) {
        ssize_t count = read(descriptor, buffer, sizeof(buffer));
        if (count == 0) {
            break;
        }
        if (count < 0) {
            if (errno == EINTR) {
                continue;
            }
            readSucceeded = NO;
            break;
        }
        CC_SHA256_Update(&sha, buffer, (CC_LONG)count);
        total += (unsigned long long)count;
    }
    close(descriptor);
    if (!readSucceeded) {
        return nil;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &sha);
    return @{
        @"size": @(total),
        @"sha256": editDigestBytes(digest, CC_SHA256_DIGEST_LENGTH),
    };
}

static NSArray<NSURL *> *editFileURLsForAttachment(id attachment) {
    NSMutableArray<NSURL *> *urls = [NSMutableArray array];
    NSMutableSet<NSString *> *seen = [NSMutableSet set];
    for (id value in @[
        NCInstance0(attachment, @selector(fileURL)) ?: [NSNull null],
        NCInstance0(editValueForKey(attachment, @"media"), @selector(mediaURL)) ?: [NSNull null],
        NCInstance0(editValueForKey(attachment, @"media"), @selector(exportableMediaURL)) ?: [NSNull null],
    ]) {
        if (![value isKindOfClass:[NSURL class]] || ![(NSURL *)value isFileURL]) {
            continue;
        }
        NSString *path = [(NSURL *)value path];
        if (path.length && ![seen containsObject:path]) {
            [seen addObject:path];
            [urls addObject:value];
        }
    }
    return urls;
}

static BOOL editVerifyFileAttachment(
    id attachment,
    NSDictionary *expectation,
    BOOL requirePersistedCopy,
    NSString **errorOut
) {
    NSString *expectedID = expectation[@"identifier"];
    NSString *expectedFilename = expectation[@"expectedFilename"];
    NSString *expectedUTI = expectation[@"expectedUti"];
    NSNumber *expectedSize = expectation[@"expectedSize"];
    NSString *expectedHash = expectation[@"expectedSha256"];
    if (![objectIdentifier(attachment) isEqualToString:expectedID]) {
        if (errorOut) {
            *errorOut = @"A file attachment identifier changed during materialization";
        }
        return NO;
    }
    id media = editValueForKey(attachment, @"media");
    NSString *actualFilename = editValueForKey(attachment, @"filename");
    if (!actualFilename.length) {
        actualFilename = editValueForKey(media, @"filename");
    }
    NSString *actualUTI = NCInstance0(attachment, @selector(typeUTI));
    if (![actualFilename isEqualToString:expectedFilename] ||
        ![actualUTI isEqualToString:expectedUTI]) {
        if (errorOut) {
            *errorOut = [NSString stringWithFormat:
                @"A file attachment did not preserve its expected filename and UTI "
                 "(filename '%@', expected '%@'; UTI '%@', expected '%@')",
                actualFilename ?: @"",
                expectedFilename ?: @"",
                actualUTI ?: @"",
                expectedUTI ?: @""];
        }
        return NO;
    }
    if (!media || !objectIdentifier(media).length) {
        if (errorOut) {
            *errorOut = @"A file attachment has no native media object";
        }
        return NO;
    }
    id fileSize = editValueForKey(attachment, @"fileSize");
    if (![fileSize isKindOfClass:[NSNumber class]] ||
        [fileSize unsignedLongLongValue] != expectedSize.unsignedLongLongValue) {
        if (errorOut) {
            *errorOut = @"A file attachment has the wrong persisted byte size";
        }
        return NO;
    }

    BOOL foundReadable = NO;
    BOOL foundMatching = NO;
    NSString *stagingDirectory = expectation[@"stagingDirectory"];
    NSMutableArray<NSURL *> *candidates =
        [[editFileURLsForAttachment(attachment) mutableCopy] ?: [NSMutableArray array] mutableCopy];
    if (!requirePersistedCopy && [expectation[@"stagingPath"] isKindOfClass:[NSString class]]) {
        [candidates addObject:[NSURL fileURLWithPath:expectation[@"stagingPath"]]];
    }
    for (NSURL *url in candidates) {
        NSString *path = url.path;
        if (requirePersistedCopy && stagingDirectory.length &&
            canonicalPathIsContainedByRoot(path, stagingDirectory)) {
            continue;
        }
        NSDictionary *digest = editDigestRegularFilePath(path);
        if (!digest) {
            continue;
        }
        foundReadable = YES;
        if ([digest[@"size"] unsignedLongLongValue] == expectedSize.unsignedLongLongValue &&
            [digest[@"sha256"] isEqualToString:expectedHash]) {
            foundMatching = YES;
            break;
        }
    }
    if (!foundMatching) {
        if (errorOut) {
            *errorOut = foundReadable
                ? @"A file attachment's persisted bytes do not match the validated source"
                : @"A file attachment has no readable native media file";
        }
        return NO;
    }
    return YES;
}

static NSArray *editStableAttachmentObjects(id collection, BOOL preserveOrder, NSString **errorOut) {
    NSArray *objects = nil;
    if (!collection || collection == [NSNull null]) {
        objects = @[];
    } else if ([collection isKindOfClass:[NSArray class]]) {
        objects = collection;
    } else if ([collection isKindOfClass:[NSOrderedSet class]]) {
        objects = [(NSOrderedSet *)collection array];
    } else if ([collection respondsToSelector:@selector(allObjects)]) {
        objects = NCInstance0(collection, @selector(allObjects));
    }
    if (![objects isKindOfClass:[NSArray class]]) {
        if (errorOut) {
            *errorOut = @"Could not inspect an attachment relationship";
        }
        return nil;
    }
    for (id object in objects) {
        if (!objectIdentifier(object).length) {
            if (errorOut) {
                *errorOut = @"An attachment relationship contains an object without an identifier";
            }
            return nil;
        }
    }
    if (preserveOrder) {
        return objects;
    }
    return [objects sortedArrayUsingComparator:^NSComparisonResult(id left, id right) {
        return [objectIdentifier(left) compare:objectIdentifier(right)];
    }];
}

// Paper drawings (com.apple.paper) keep their CRDT payload in an on-disk
// bundle directory (Paper/Bundles/<identifier>.bundle/Database/data.sqlite3
// plus its WAL), not in a regular media file, so editFileURLsForAttachment
// finds nothing to digest. Walk the bundle's regular files in sorted
// relative-path order and fold each path, size, and content hash into one
// digest so the optimistic lock binds to the drawing bytes themselves.
// SQLite "-shm" index files are skipped: readers rewrite them without any
// change to the drawing, which would otherwise produce spurious conflicts.
// Any unreadable regular file fails the whole digest so the guard stays closed.
static NSDictionary *editDigestPaperBundlePath(NSString *bundlePath) {
    if (![bundlePath isKindOfClass:[NSString class]] || !bundlePath.length ||
        !bundlePath.isAbsolutePath) {
        return nil;
    }
    struct stat bundleStat;
    if (lstat(bundlePath.fileSystemRepresentation, &bundleStat) != 0 ||
        !S_ISDIR(bundleStat.st_mode)) {
        return nil;
    }
    NSError *listError = nil;
    NSArray<NSString *> *subpaths =
        [[NSFileManager defaultManager] subpathsOfDirectoryAtPath:bundlePath error:&listError];
    if (![subpaths isKindOfClass:[NSArray class]] || listError) {
        return nil;
    }
    CC_SHA256_CTX sha;
    CC_SHA256_Init(&sha);
    unsigned long long total = 0;
    NSUInteger fileCount = 0;
    for (NSString *subpath in [subpaths sortedArrayUsingSelector:@selector(compare:)]) {
        if ([subpath hasSuffix:@"-shm"]) {
            continue;
        }
        NSString *path = [bundlePath stringByAppendingPathComponent:subpath];
        struct stat entryStat;
        if (lstat(path.fileSystemRepresentation, &entryStat) != 0) {
            return nil;
        }
        if (S_ISDIR(entryStat.st_mode)) {
            continue;
        }
        NSDictionary *digest = editDigestRegularFilePath(path);
        if (!digest) {
            return nil;
        }
        NSString *entry = [NSString stringWithFormat:@"%@\n%@\n%@\n",
            subpath, [digest[@"size"] stringValue], digest[@"sha256"]];
        NSData *entryData = [entry dataUsingEncoding:NSUTF8StringEncoding];
        CC_SHA256_Update(&sha, entryData.bytes, (CC_LONG)entryData.length);
        total += [digest[@"size"] unsignedLongLongValue];
        fileCount += 1;
    }
    if (fileCount == 0) {
        return nil;
    }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &sha);
    return @{
        @"fileCount": @(fileCount),
        @"size": @(total),
        @"sha256": editDigestBytes(digest, CC_SHA256_DIGEST_LENGTH),
    };
}

// Resolve a Paper attachment's bundle directory. Prefer the attachment's own
// model URL; fall back to the account's Paper bundles directory (swizzled for
// copied stores) joined with "<identifier>.bundle", the same layout the
// Python decoder reads.
static NSString *editPaperBundlePathForFingerprint(id attachment) {
    NSString *path = paperBundlePathForAttachment(attachment);
    if (path.length) {
        return path;
    }
    NSString *identifier = objectIdentifier(attachment);
    id account = editValueForKey(attachment, @"account");
    NSURL *directory = NCInstance0(account, @selector(systemPaperBundlesDirectoryURL));
    if (!identifier.length || ![directory isKindOfClass:[NSURL class]] ||
        !directory.isFileURL) {
        return nil;
    }
    return [directory.path stringByAppendingPathComponent:
        [identifier stringByAppendingPathExtension:@"bundle"]];
}

static NSDictionary *attachmentFingerprint(id attachment) {
    NSMutableDictionary *fingerprint = [NSMutableDictionary dictionary];
    NSString *identifier = objectIdentifier(attachment);
    if (identifier.length) {
        fingerprint[@"identifier"] = identifier;
    }
    NSString *uti = NCInstance0(attachment, @selector(typeUTI));
    if ([uti isKindOfClass:[NSString class]]) {
        fingerprint[@"typeUTI"] = uti;
    }
    fingerprint[@"markedForDeletion"] = @(objectMarkedForDeletion(attachment));
    id parent = editValueForKey(attachment, @"parentAttachment");
    NSString *parentIdentifier = objectIdentifier(parent);
    fingerprint[@"parentIdentifier"] = parentIdentifier ?: [NSNull null];
    for (NSString *key in @[@"filename", @"fileSize", @"mergeableData"]) {
        id value = editValueForKey(attachment, key);
        if ([value isKindOfClass:[NSData class]]) {
            fingerprint[[key stringByAppendingString:@"Digest"]] =
                editHexDigest((NSData *)value) ?: [NSNull null];
        } else if ([value isKindOfClass:[NSString class]] ||
                   [value isKindOfClass:[NSNumber class]]) {
            fingerprint[key] = value;
        }
    }
    id media = editValueForKey(attachment, @"media");
    NSString *mediaIdentifier = objectIdentifier(media);
    fingerprint[@"mediaIdentifier"] = mediaIdentifier ?: [NSNull null];

    NSMutableArray<NSDictionary *> *assetDigests = [NSMutableArray array];
    for (NSURL *url in editFileURLsForAttachment(attachment)) {
        NSDictionary *digest = editDigestRegularFilePath(url.path);
        if (digest) {
            [assetDigests addObject:digest];
        }
    }
    [assetDigests sortUsingComparator:^NSComparisonResult(NSDictionary *left, NSDictionary *right) {
        NSComparisonResult byHash = [left[@"sha256"] compare:right[@"sha256"]];
        if (byHash != NSOrderedSame) {
            return byHash;
        }
        return [[left[@"size"] stringValue] compare:[right[@"size"] stringValue]];
    }];
    fingerprint[@"assetDigests"] = assetDigests;
    // Paper drawings have no regular media file, so assetDigests stays empty.
    // Bind the guard to the bundle bytes instead of exempting the UTI. The
    // snapshot comparison and its canonical digest pick this key up with the
    // rest of the fingerprint, so a drawing edited after planning fails closed.
    if ([[uti lowercaseString] isEqualToString:@"com.apple.paper"]) {
        fingerprint[@"paperDigest"] =
            editDigestPaperBundlePath(editPaperBundlePathForFingerprint(attachment))
            ?: [NSNull null];
    }
    return fingerprint;
}

static NSString *editCanonicalJSONObjectDigest(id object) {
    if (!object || ![NSJSONSerialization isValidJSONObject:object]) {
        return nil;
    }
    NSError *error = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:object
                                                   options:NSJSONWritingSortedKeys
                                                     error:&error];
    return data && !error ? editHexDigest(data) : nil;
}

static NSDictionary *fullAttachmentSnapshot(id note, NSString **errorOut) {
    NSMutableDictionary *relationships = [NSMutableDictionary dictionary];
    NSMutableDictionary<NSString *, id> *unique = [NSMutableDictionary dictionary];
    for (NSString *relationshipName in @[
        @"attachments", @"attachmentsInOrder", @"visibleAttachments",
    ]) {
        id collection = nil;
        @try {
            collection = [relationshipName isEqualToString:@"attachments"]
                ? editValueForKey(note, relationshipName)
                : NCInstance0(note, NSSelectorFromString(relationshipName));
        } @catch (__unused NSException *exception) {
            if (errorOut) {
                *errorOut = @"Could not inspect a top-level attachment relationship";
            }
            return nil;
        }
        if (!collection) {
            if (errorOut) {
                *errorOut = @"A required top-level attachment relationship is unavailable";
            }
            return nil;
        }
        BOOL preserveOrder = [relationshipName isEqualToString:@"attachmentsInOrder"];
        NSArray *objects = editStableAttachmentObjects(collection, preserveOrder, errorOut);
        if (!objects) {
            return nil;
        }
        NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
        for (id attachment in objects) {
            NSString *identifier = objectIdentifier(attachment);
            [identifiers addObject:identifier];
            unique[identifier] = attachment;
        }
        relationships[relationshipName] = identifiers;
    }

    id inlineCollection = editValueForKey(note, @"inlineAttachments");
    if (inlineCollection) {
        NSArray *objects = editStableAttachmentObjects(inlineCollection, NO, errorOut);
        if (!objects) {
            return nil;
        }
        NSMutableArray<NSString *> *identifiers = [NSMutableArray array];
        for (id attachment in objects) {
            NSString *identifier = objectIdentifier(attachment);
            [identifiers addObject:identifier];
            unique[identifier] = attachment;
        }
        relationships[@"inlineAttachments"] = identifiers;
    }

    NSMutableArray<NSDictionary *> *fingerprints = [NSMutableArray array];
    for (NSString *identifier in [[unique allKeys] sortedArrayUsingSelector:@selector(compare:)]) {
        [fingerprints addObject:attachmentFingerprint(unique[identifier])];
    }
    return @{
        @"relationships": relationships,
        @"fingerprints": fingerprints,
    };
}

// Attachment-preserving compose is deliberately narrower than the full
// snapshot. It requires the authoritative relationship, rejects nested shapes,
// and refuses byte-backed attachments whose native asset cannot be read. The
// ordinary guarded compose path remains attachment-free.
//
// Relocation passes requirePayloads NO. It keeps every structural check but
// accepts a table, file, image, or drawing whose bytes are not on this Mac: the
// fingerprint records that payload as missing, a download before apply changes
// the revision, and a move or trash never rewrites the attachment.
static NSDictionary *preservedAttachmentSnapshot(
    id note,
    BOOL requirePayloads,
    NSString **errorOut
) {
    NSDictionary *snapshot = fullAttachmentSnapshot(note, errorOut);
    if (!snapshot) {
        return nil;
    }
    NSDictionary *relationships = [snapshot[@"relationships"]
        isKindOfClass:[NSDictionary class]]
        ? snapshot[@"relationships"]
        : nil;
    NSArray *fingerprints = [snapshot[@"fingerprints"] isKindOfClass:[NSArray class]]
        ? snapshot[@"fingerprints"]
        : nil;
    if (!relationships || !fingerprints || !relationships[@"attachments"]) {
        if (errorOut) {
            *errorOut = @"Cannot inspect the complete authoritative attachment snapshot";
        }
        return nil;
    }

    NSMutableSet<NSString *> *relationshipIdentifiers = [NSMutableSet set];
    for (id value in [relationships allValues]) {
        if (![value isKindOfClass:[NSArray class]]) {
            if (errorOut) {
                *errorOut = @"An attachment relationship snapshot is malformed";
            }
            return nil;
        }
        for (id identifier in (NSArray *)value) {
            if (![identifier isKindOfClass:[NSString class]] ||
                ![(NSString *)identifier length]) {
                if (errorOut) {
                    *errorOut = @"An attachment relationship has no stable identifier";
                }
                return nil;
            }
            [relationshipIdentifiers addObject:identifier];
        }
    }

    NSMutableSet<NSString *> *fingerprintIdentifiers = [NSMutableSet set];
    for (id value in fingerprints) {
        if (![value isKindOfClass:[NSDictionary class]]) {
            if (errorOut) {
                *errorOut = @"An attachment fingerprint is malformed";
            }
            return nil;
        }
        NSDictionary *fingerprint = value;
        NSString *identifier = [fingerprint[@"identifier"] isKindOfClass:[NSString class]]
            ? fingerprint[@"identifier"]
            : nil;
        NSString *uti = [fingerprint[@"typeUTI"] isKindOfClass:[NSString class]]
            ? [fingerprint[@"typeUTI"] lowercaseString]
            : nil;
        if (!identifier.length || !uti.length ||
            [fingerprintIdentifiers containsObject:identifier]) {
            if (errorOut) {
                *errorOut = @"An attachment lacks a unique identifier or native UTI";
            }
            return nil;
        }
        [fingerprintIdentifiers addObject:identifier];
        if (!requirePayloads) {
            continue;
        }
        NSArray *assetDigests = [fingerprint[@"assetDigests"] isKindOfClass:[NSArray class]]
            ? fingerprint[@"assetDigests"]
            : nil;
        BOOL isTable = [uti isEqualToString:@"com.apple.notes.table"];
        BOOL isPaper = [uti isEqualToString:@"com.apple.paper"];
        BOOL isPayloadless = isTable || [uti isEqualToString:@"public.url"] ||
            [uti hasPrefix:@"com.apple.notes.inlinetextattachment."];
        if (isTable &&
            ![fingerprint[@"mergeableDataDigest"] isKindOfClass:[NSString class]]) {
            if (errorOut) {
                *errorOut = @"A preserved table has no stable native mergeable payload";
            }
            return nil;
        }
        // Paper is byte-backed by a bundle directory rather than a media file:
        // require its bundle digest instead of an asset digest.
        NSDictionary *paperDigest =
            [fingerprint[@"paperDigest"] isKindOfClass:[NSDictionary class]]
                ? fingerprint[@"paperDigest"]
                : nil;
        if (isPaper && ![paperDigest[@"sha256"] isKindOfClass:[NSString class]]) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Attachment %@ has no readable Paper bundle bytes", identifier];
            }
            return nil;
        }
        if (!isPayloadless && !isPaper && assetDigests.count == 0) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Attachment %@ has no readable native asset bytes", identifier];
            }
            return nil;
        }
    }
    if (![relationshipIdentifiers isEqual:fingerprintIdentifiers]) {
        if (errorOut) {
            *errorOut = @"Attachment relationships and payload fingerprints disagree";
        }
        return nil;
    }
    return snapshot;
}

static NSDictionary *composePreservedAttachmentSnapshot(
    id note,
    NSString **errorOut
) {
    return preservedAttachmentSnapshot(note, YES, errorOut);
}

static NSSet<NSString *> *composeEnlistPreservedAttachments(
    id note,
    NSDictionary *snapshot,
    NSManagedObjectContext *moc,
    NSString **errorOut
) {
    NSMutableSet<NSString *> *lockedURIs = [NSMutableSet set];
    NSArray *fingerprints = [snapshot[@"fingerprints"] isKindOfClass:[NSArray class]]
        ? snapshot[@"fingerprints"]
        : nil;
    if (!fingerprints || !moc) {
        if (errorOut) {
            *errorOut = @"Preserved attachments are not available for optimistic locking";
        }
        return nil;
    }
    for (NSDictionary *fingerprint in fingerprints) {
        NSString *identifier = fingerprint[@"identifier"];
        id attachment = NCInstance1(note, @selector(attachmentWithIdentifier:), identifier);
        if (!attachment) {
            attachment = fetchByIdentifier(moc, @"ICAttachment", identifier);
        }
        if (!attachment) {
            attachment = fetchByIdentifier(moc, @"ICInlineAttachment", identifier);
        }
        if (![attachment isKindOfClass:[NSManagedObject class]] ||
            [(NSManagedObject *)attachment managedObjectContext] != moc) {
            if (errorOut) {
                *errorOut = @"A preserved attachment is unavailable for optimistic locking";
            }
            return nil;
        }

        BOOL enlisted = NO;
        for (NSString *key in @[@"mergeableData", @"filename", @"fileSize", @"typeUTI"]) {
            id stableValue = editValueForKey(attachment, key);
            if (!stableValue || stableValue == [NSNull null] ||
                ([stableValue respondsToSelector:@selector(length)] &&
                 [stableValue length] == 0)) {
                continue;
            }
            @try {
                [attachment setValue:stableValue forKey:key];
                [moc processPendingChanges];
            } @catch (__unused NSException *exception) {
                continue;
            }
            if ([moc.updatedObjects containsObject:attachment]) {
                enlisted = YES;
                break;
            }
        }
        if (!enlisted) {
            if (errorOut) {
                *errorOut = [NSString stringWithFormat:
                    @"Attachment %@ cannot participate in optimistic locking", identifier];
            }
            return nil;
        }
        NSString *uri = [[[(NSManagedObject *)attachment objectID] URIRepresentation]
            absoluteString];
        if (!uri.length) {
            if (errorOut) {
                *errorOut = @"A preserved attachment has no stable object identity";
            }
            return nil;
        }
        [lockedURIs addObject:uri];
    }
    return lockedURIs;
}

static NSDictionary *composeVerifyPreservedResult(
    NSString *identifier,
    NSAttributedString *expectedBody,
    NSDictionary *expectedAttachments
) {
    NSString *path = nil;
    NSString *error = nil;
    NSManagedObjectContext *verify = buildManagedObjectContext(&path, &error);
    if (!verify) {
        return @{ @"error": error ?: @"Could not create a fresh verification context" };
    }
    id note = resolveNote(identifier, verify);
    if (!note) {
        return @{ @"error": @"Note disappeared after attachment-preserving compose" };
    }
    NSMutableAttributedString *actualBody =
        mergeableAttributedStringContent(noteMergeableString(note));
    if (!actualBody) {
        return @{ @"error": @"Could not read the saved native attributed string" };
    }
    NSString *expectedDigest = editAttributedDigest(expectedBody);
    NSString *actualDigest = editAttributedDigest(actualBody);
    if (!expectedDigest.length || ![expectedDigest isEqualToString:actualDigest]) {
        return @{
            @"error": @"Saved native attributed string does not match the compose plan",
            @"expectedDigest": expectedDigest ?: [NSNull null],
            @"actualDigest": actualDigest ?: [NSNull null],
        };
    }
    NSString *attachmentError = nil;
    NSDictionary *actualAttachments =
        composePreservedAttachmentSnapshot(note, &attachmentError);
    if (!actualAttachments || ![actualAttachments isEqual:expectedAttachments]) {
        return @{
            @"error": attachmentError ?:
                @"Attachment-preserving compose changed an attachment relationship or payload",
        };
    }
    NSString *revisionAfter = editRevision(note, actualBody);
    NSString *attachmentDigest = editCanonicalJSONObjectDigest(actualAttachments);
    if (!revisionAfter.length || !attachmentDigest.length) {
        return @{ @"error": @"Could not compute post-compose verification digests" };
    }
    return @{
        @"revisionAfter": revisionAfter,
        @"attributedDigest": actualDigest,
        @"attachmentSnapshotDigest": attachmentDigest,
    };
}

static NSSet<NSString *> *editDirtyAttachmentObjectURIs(NSManagedObjectContext *moc) {
    NSMutableSet<NSString *> *result = [NSMutableSet set];
    NSMutableSet *objects = [NSMutableSet set];
    [objects unionSet:moc.insertedObjects];
    [objects unionSet:moc.updatedObjects];
    [objects unionSet:moc.deletedObjects];
    for (id value in objects) {
        if (![value isKindOfClass:[NSManagedObject class]]) {
            continue;
        }
        NSEntityDescription *entity = [(NSManagedObject *)value entity];
        BOOL attachmentLike = NO;
        for (NSEntityDescription *cursor = entity; cursor; cursor = cursor.superentity) {
            if ([cursor.name rangeOfString:@"Attachment"].location != NSNotFound) {
                attachmentLike = YES;
                break;
            }
        }
        if (!attachmentLike) {
            continue;
        }
        NSString *uri = [[[(NSManagedObject *)value objectID] URIRepresentation] absoluteString];
        [result addObject:uri ?: objectIdentifier(value) ?: @"<unknown-attachment>"];
    }
    return result;
}

static NSDictionary *editVerifyCommittedResult(
    NSString *identifier,
    NSAttributedString *expected,
    NSArray<NSString *> *removedAttachmentIDs,
    NSArray<NSString *> *newAttachmentIDs,
    NSDictionary<NSString *, NSString *> *newAttachmentUTIs,
    NSDictionary<NSString *, NSDictionary *> *fileExpectations
) {
    NSString *path = nil;
    NSString *error = nil;
    NSManagedObjectContext *verifyContext = buildManagedObjectContext(&path, &error);
    if (!verifyContext) {
        return @{ @"error": error ?: @"Could not create a fresh verification context" };
    }
    id verifiedNote = resolveNote(identifier, verifyContext);
    if (!verifiedNote) {
        return @{ @"error": @"Note disappeared after edit save" };
    }
    NSMutableAttributedString *actual = mergeableAttributedStringContent(noteMergeableString(verifiedNote));
    if (!actual) {
        return @{ @"error": @"Could not read the saved native attributed string" };
    }
    NSString *expectedDigest = editAttributedDigest(expected);
    NSString *actualDigest = editAttributedDigest(actual);
    if (!expectedDigest.length || ![expectedDigest isEqualToString:actualDigest]) {
        return @{
            @"error": @"Saved native attributed string does not match the edit plan",
            @"expectedDigest": expectedDigest ?: [NSNull null],
            @"actualDigest": actualDigest ?: [NSNull null],
        };
    }
    for (NSString *removedID in removedAttachmentIDs) {
        if (editGlyphCount(actual, removedID, nil) != 0) {
            return @{ @"error": @"A displaced attachment glyph still exists after save" };
        }
        id oldAttachment = fetchByIdentifier(verifyContext, @"ICAttachment", removedID);
        if (oldAttachment && !objectMarkedForDeletion(oldAttachment)) {
            return @{ @"error": @"A displaced attachment was not tombstoned" };
        }
    }
    for (NSString *newID in newAttachmentIDs) {
        NSString *expectedUTI = newAttachmentUTIs[newID];
        if (editGlyphCount(actual, newID, expectedUTI) != 1) {
            return @{ @"error": @"A new attachment does not have exactly one persisted glyph" };
        }
        id attachment = fetchByIdentifier(verifyContext, @"ICAttachment", newID);
        if (!editAttachmentOwnedByNote(attachment, verifiedNote)) {
            return @{ @"error": @"A new attachment did not persist as an active top-level child" };
        }
        NSDictionary *fileExpectation = fileExpectations[newID];
        if (fileExpectation) {
            NSString *fileError = nil;
            if (!editVerifyFileAttachment(
                    attachment, fileExpectation, YES, &fileError)) {
                return @{
                    @"error": fileError ?: @"A file attachment failed persisted media verification",
                };
            }
        }
    }
    NSString *revisionAfter = editRevision(verifiedNote, actual);
    if (!revisionAfter.length) {
        return @{ @"error": @"Could not compute the post-edit revision" };
    }
    return @{
        @"revisionAfter": revisionAfter,
        @"attributedDigest": actualDigest,
    };
}

static NSDictionary *verifyStandaloneAttachment(
    NSString *noteIdentifier,
    NSString *attachmentIdentifier,
    NSString *expectedUTI,
    NSString *expectedFilename,
    NSNumber *expectedSize,
    NSString *expectedSha256,
    NSDictionary *fileExpectation
) {
    NSString *path = nil;
    NSString *error = nil;
    NSManagedObjectContext *verifyContext = buildManagedObjectContext(&path, &error);
    if (!verifyContext) {
        return @{ @"error": error ?: @"Could not create a fresh verification context" };
    }
    id note = resolveNote(noteIdentifier, verifyContext);
    if (!note) {
        return @{ @"error": @"Note disappeared after attachment save" };
    }
    NSMutableAttributedString *actual =
        mergeableAttributedStringContent(noteMergeableString(note));
    if (!actual || editGlyphCount(actual, attachmentIdentifier, expectedUTI) != 1) {
        return @{ @"error": @"Saved attachment does not have exactly one native glyph" };
    }
    id attachment = fetchByIdentifier(verifyContext, @"ICAttachment", attachmentIdentifier);
    if (!editAttachmentOwnedByNote(attachment, note)) {
        return @{ @"error": @"Saved attachment is not an active top-level child of the note" };
    }
    if (fileExpectation) {
        NSString *fileError = nil;
        if (!editVerifyFileAttachment(
                attachment, fileExpectation, YES, &fileError)) {
            return @{
                @"error": fileError ?:
                    @"Saved attachment failed persisted media verification",
            };
        }
    }
    id media = editValueForKey(attachment, @"media");
    NSString *actualFilename = editValueForKey(attachment, @"filename");
    if (!actualFilename.length) {
        actualFilename = editValueForKey(media, @"filename");
    }
    NSString *actualUTI = NCInstance0(attachment, @selector(typeUTI));
    NSNumber *fileSize = editValueForKey(attachment, @"fileSize");
    if (![actualUTI isKindOfClass:[NSString class]] || !actualUTI.length) {
        return @{ @"error": @"Saved attachment has no native UTI" };
    }
    if (expectedUTI.length && ![actualUTI isEqualToString:expectedUTI]) {
        return @{ @"error": @"Saved attachment UTI changed after save" };
    }
    if (expectedFilename.length && ![actualFilename isEqualToString:expectedFilename]) {
        return @{ @"error": @"Saved attachment filename changed after save" };
    }
    if (![fileSize isKindOfClass:[NSNumber class]] ||
        ![expectedSize isKindOfClass:[NSNumber class]] ||
        [fileSize unsignedLongLongValue] != [expectedSize unsignedLongLongValue]) {
        return @{ @"error": @"Saved attachment has the wrong native byte size" };
    }
    if (![expectedSha256 isKindOfClass:[NSString class]] || !expectedSha256.length) {
        return @{ @"error": @"Attachment source digest was unavailable for verification" };
    }

    NSMutableArray<NSString *> *assetPaths = [NSMutableArray array];
    BOOL foundReadableAsset = NO;
    BOOL foundMatchingAsset = NO;
    NSString *stagingRoot = [fileExpectation[@"stagingDirectory"]
        isKindOfClass:[NSString class]]
        ? fileExpectation[@"stagingDirectory"]
        : nil;
    for (NSURL *url in editFileURLsForAttachment(attachment)) {
        NSString *assetPath = canonicalStorePath(url.path);
        if (!assetPath.length) {
            continue;
        }
        if (stagingRoot.length &&
            canonicalPathIsContainedByRoot(assetPath, stagingRoot)) {
            continue;
        }
        if (gCopyStoreDir.length &&
            !canonicalPathIsContainedByRoot(assetPath, gCopyStoreDir)) {
            return @{ @"error": @"Saved attachment asset escaped the copy-store root" };
        }
        NSDictionary *digest = editDigestRegularFilePath(assetPath);
        if (!digest) {
            continue;
        }
        [assetPaths addObject:assetPath];
        foundReadableAsset = YES;
        if ([digest[@"size"] unsignedLongLongValue] ==
                [expectedSize unsignedLongLongValue] &&
            [digest[@"sha256"] isEqualToString:expectedSha256]) {
            foundMatchingAsset = YES;
        }
    }
    if (gCopyStoreDir.length && assetPaths.count == 0) {
        return @{ @"error": @"Saved attachment has no verifiable copy-store asset path" };
    }
    if (!foundMatchingAsset) {
        return @{
            @"error": foundReadableAsset
                ? @"Saved attachment bytes do not match the validated source"
                : @"Saved attachment has no readable persisted media file",
        };
    }
    NSMutableDictionary *verified = [NSMutableDictionary dictionaryWithDictionary:@{
        @"typeUTI": actualUTI,
        @"filename": actualFilename ?: @"",
        @"fileSize": fileSize,
        @"sha256": expectedSha256,
        @"glyphCount": @1,
    }];
    if (assetPaths.count) {
        verified[@"assetPaths"] = assetPaths;
    }
    return verified;
}

static void handleEditNote(NSDictionary *cmd, id context) {
    NSManagedObjectContext *moc = [context isKindOfClass:[NSManagedObjectContext class]]
        ? (NSManagedObjectContext *)context
        : nil;
    if (!moc) {
        failWithCode(@"context_unavailable", @"edit_note requires a Core Data context");
    }
    editRejectUnknownKeys(
        cmd,
        [NSSet setWithArray:@[
            @"action", @"schemaVersion", @"identifier", @"ifRevision",
            @"dryRun", @"requireNonSystemPaper", @"operations",
            @"scopeGuard", @"ifFolderIdentifier",
        ]],
        @"edit_note request"
    );
    if (!editJSONNumberIsInteger(cmd[@"schemaVersion"], 1, 1)) {
        failWithCode(@"invalid_request", @"edit_note schemaVersion must be 1");
    }
    NSString *rawIdentifier = [cmd[@"identifier"] isKindOfClass:[NSString class]]
        ? cmd[@"identifier"]
        : nil;
    NSUUID *noteUUID = rawIdentifier.length
        ? [[NSUUID alloc] initWithUUIDString:rawIdentifier]
        : nil;
    if (!noteUUID) {
        failWithCode(@"invalid_request", @"edit_note identifier must be a note UUID");
    }
    NSString *identifier = [[noteUUID UUIDString] uppercaseString];
    id dryRunValue = cmd[@"dryRun"];
    if (dryRunValue != nil &&
        (![dryRunValue isKindOfClass:[NSNumber class]] ||
         CFGetTypeID((__bridge CFTypeRef)dryRunValue) != CFBooleanGetTypeID())) {
        failWithCode(@"invalid_request", @"dryRun must be a boolean");
    }
    BOOL dryRun = [dryRunValue respondsToSelector:@selector(boolValue)]
        ? [dryRunValue boolValue]
        : NO;
    id ifRevisionValue = cmd[@"ifRevision"];
    if (ifRevisionValue != nil && ![ifRevisionValue isKindOfClass:[NSString class]]) {
        failWithCode(@"invalid_request", @"ifRevision must be a string");
    }
    NSString *ifRevision = [ifRevisionValue isKindOfClass:[NSString class]]
        ? ifRevisionValue
        : nil;
    if (ifRevisionValue != nil && !ifRevision.length) {
        failWithCode(@"invalid_request", @"ifRevision must not be empty");
    }
    id requireNonSystemPaperValue = cmd[@"requireNonSystemPaper"];
    if (requireNonSystemPaperValue != nil &&
        !NCIsJSONBoolean(requireNonSystemPaperValue)) {
        failWithCode(@"invalid_request", @"requireNonSystemPaper must be a boolean");
    }
    BOOL requireNonSystemPaper =
        [requireNonSystemPaperValue respondsToSelector:@selector(boolValue)]
            ? [requireNonSystemPaperValue boolValue]
            : NO;
    NSArray *operations = [cmd[@"operations"] isKindOfClass:[NSArray class]]
        ? cmd[@"operations"]
        : nil;
    if (!operations.count || operations.count > kMaxEditOperations) {
        failWithCode(@"invalid_request", @"operations must contain between 1 and 256 entries");
    }
    id note = resolveNote(identifier, moc);
    requireWritableNoteBody(note);
    if (requireNonSystemPaper) {
        requireNonSystemPaperNote(note, @"edit target");
    }
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *liveContent = mergeableAttributedStringContent(mergeable);
    if (!mergeable || !liveContent ||
        !NCResponds(mergeable, @selector(replaceCharactersInRange:withAttributedString:))) {
        failWithCode(@"cloud_incomplete", @"Note has no complete editable native attributed content");
    }
    NSAttributedString *snapshot = [liveContent copy];
    if (dryRun || ifRevision.length) {
        requireAttachmentFreeGuardedNote(note, snapshot);
    }
    NSString *revisionBefore = editRevision(note, snapshot);
    if (!revisionBefore.length) {
        failWithCode(@"internal_error", @"Could not compute native edit revision");
    }
    if (ifRevision.length && ![ifRevision isEqualToString:revisionBefore]) {
        failWithCode(@"revision_conflict", @"Note revision changed before edit planning");
    }

    NSMutableArray<NSMutableDictionary *> *allTargets = [NSMutableArray array];
    NSMutableArray<NSDictionary *> *operationSummaries = [NSMutableArray array];
    NSUInteger plannedAttachmentCreations = 0;
    NSUInteger plannedAttachmentRemovals = 0;
    NSMutableSet<NSString *> *operationIDs = [NSMutableSet set];

    for (NSUInteger operationIndex = 0; operationIndex < operations.count; operationIndex++) {
        id operationValue = operations[operationIndex];
        if (![operationValue isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_request", @"operation entries must be objects");
        }
        NSDictionary *operation = operationValue;
        NSString *operationOp = [operation[@"op"] isKindOfClass:[NSString class]]
            ? operation[@"op"]
            : nil;
        BOOL isInsertAfter = [operationOp isEqualToString:@"insert_after"];
        editRejectUnknownKeys(
            operation,
            [NSSet setWithArray:@[
                @"id", @"op", @"selector", @"replacement", @"expectedCount",
            ]],
            [NSString stringWithFormat:@"operation %lu", (unsigned long)operationIndex]
        );
        if (![operationOp isEqualToString:@"replace"] && !isInsertAfter) {
            failWithCode(
                @"invalid_request",
                @"operation op must be 'replace' or 'insert_after'"
            );
        }
        id operationIDValue = operation[@"id"];
        if (operationIDValue != nil) {
            if (![operationIDValue isKindOfClass:[NSString class]] ||
                [(NSString *)operationIDValue length] == 0 ||
                [(NSString *)operationIDValue length] > 128) {
                failWithCode(@"invalid_request", @"operation id must be 1 through 128 characters");
            }
            if ([operationIDs containsObject:operationIDValue]) {
                failWithCode(@"invalid_request", @"operation ids must be unique");
            }
            [operationIDs addObject:operationIDValue];
        }
        id expectedCount = operation[@"expectedCount"];
        if (expectedCount == nil) {
            expectedCount = @1;
        }
        if (!editJSONNumberIsInteger(expectedCount, 1, 10000)) {
            failWithCode(@"invalid_request", @"operation expectedCount must be an integer from 1 through 10000");
        }
        NSMutableDictionary *selector = [operation[@"selector"] isKindOfClass:[NSDictionary class]]
            ? [operation[@"selector"] mutableCopy]
            : nil;
        if (!selector) {
            failWithCode(@"invalid_request", @"operation selector must be an object");
        }
        NSString *selectorKind = [selector[@"kind"] isKindOfClass:[NSString class]]
            ? selector[@"kind"]
            : nil;
        if ([selectorKind isEqualToString:@"text"]) {
            editRejectUnknownKeys(
                selector,
                [NSSet setWithArray:@[
                    @"kind", @"text", @"scope", @"match", @"occurrence",
                ]],
                @"text selector"
            );
        } else if ([selectorKind isEqualToString:@"blank"]) {
            editRejectUnknownKeys(
                selector,
                [NSSet setWithArray:@[@"kind", @"style", @"occurrence"]],
                @"blank selector"
            );
        } else if ([selectorKind isEqualToString:@"styled"]) {
            editRejectUnknownKeys(
                selector,
                [NSSet setWithArray:@[@"kind", @"style", @"occurrence"]],
                @"styled selector"
            );
        } else if ([selectorKind isEqualToString:@"attachment"]) {
            editRejectUnknownKeys(
                selector,
                [NSSet setWithArray:@[@"kind", @"identifier", @"expectedUti"]],
                @"attachment selector"
            );
        } else {
            failWithCode(@"invalid_request", @"selector kind must be text, blank, styled, or attachment");
        }
        // A styled selector names a paragraph the caller cannot quote back, so
        // it may only anchor an insert.  Nothing addressed that way is ever
        // rewritten or deleted.
        if ([selectorKind isEqualToString:@"styled"] && !isInsertAfter) {
            failWithCode(
                @"incompatible_selection",
                @"Styled selectors are only valid for insert_after"
            );
        }
        if (isInsertAfter && [selectorKind isEqualToString:@"attachment"]) {
            failWithCode(
                @"incompatible_selection",
                @"insert_after anchors a paragraph; attachment selectors are not anchors"
            );
        }
        selector[@"expectedCount"] = expectedCount;
        NSDictionary *replacement = editValidateReplacement(operation[@"replacement"]);
        if ([selectorKind isEqualToString:@"attachment"] &&
            ![replacement[@"kind"] isEqualToString:@"blocks"]) {
            failWithCode(
                @"incompatible_selection",
                @"Attachment selectors require replacement.blocks"
            );
        }
        // A blank selector deletes and nothing else -- when it is replacing.  Its
        // target range takes in the paragraph terminator, so writing anything
        // into it would splice the row into its neighbor, and a paragraph picked
        // by style alone is not one a caller can be trusted to have meant to
        // write into.  As an insert_after anchor it is not written into at all.
        if ([selectorKind isEqualToString:@"blank"] && !isInsertAfter &&
            (![replacement[@"kind"] isEqualToString:@"blocks"] ||
             [(NSArray *)replacement[@"value"] count] != 0)) {
            failWithCode(
                @"incompatible_selection",
                @"Blank selectors require an empty replacement.blocks array"
            );
        }
        // An insert writes whole paragraphs through a zero-length range: there
        // is no existing run to inherit attributes from, which is exactly what
        // text/runs replacements need, and an empty block array would be a
        // no-op dressed up as an edit.
        if (isInsertAfter) {
            if (![replacement[@"kind"] isEqualToString:@"blocks"] ||
                [(NSArray *)replacement[@"value"] count] == 0) {
                failWithCode(
                    @"incompatible_selection",
                    @"insert_after requires a non-empty replacement.blocks array"
                );
            }
            for (NSDictionary *block in replacement[@"value"]) {
                if ([block[@"type"] isEqualToString:@"title"]) {
                    failWithCode(
                        @"title_invariant",
                        @"insert_after cannot introduce a title block"
                    );
                }
            }
        }
        if ([replacement[@"kind"] isEqualToString:@"blocks"]) {
            editRequireBlockCapabilities(replacement[@"value"], note);
        }
        BOOL requireGlyphOnlyParagraph =
            [selectorKind isEqualToString:@"attachment"] &&
            [replacement[@"kind"] isEqualToString:@"blocks"] &&
            [(NSArray *)replacement[@"value"] count] > 0;
        NSArray<NSDictionary *> *resolved = editResolveSelector(
            selector, note, snapshot, moc, requireGlyphOnlyParagraph
        );
        if (isInsertAfter) {
            // The selector picked anchors; every write lands just past one.
            NSMutableArray<NSDictionary *> *insertTargets =
                [NSMutableArray arrayWithCapacity:resolved.count];
            for (NSDictionary *anchor in resolved) {
                [insertTargets addObject:editInsertTargetForAnchor(anchor, snapshot)];
            }
            resolved = insertTargets;
        }
        if (allTargets.count + resolved.count > kMaxEditTargets) {
            failWithCode(@"invalid_request", @"edit plan exceeds the 10000-target safety limit");
        }

        NSUInteger operationRemovals = 0;
        for (NSDictionary *targetValue in resolved) {
            NSMutableDictionary *target = [targetValue mutableCopy];
            if ([replacement[@"kind"] isEqualToString:@"blocks"] &&
                [target[@"kind"] isEqualToString:@"text"]) {
                NSRange selectedRange = [target[@"range"] rangeValue];
                NSRange paragraphRange = [target[@"paragraphRange"] rangeValue];
                if (!NSEqualRanges(selectedRange, paragraphRange)) {
                    failWithCode(
                        @"incompatible_selection",
                        @"Block replacement requires the text selector to match one whole paragraph"
                    );
                }
                id paragraphStyle = paragraphRange.length
                    ? [snapshot attribute:kTTStyleAttribute
                                  atIndex:paragraphRange.location
                           effectiveRange:NULL]
                    : nil;
                BOOL targetsTitle =
                    paragraphStyleValue(paragraphStyle) == kTTStyleTitle;
                if (targetsTitle) {
                    NSArray *blocks = replacement[@"value"];
                    NSDictionary *onlyBlock = blocks.count == 1 ? blocks.firstObject : nil;
                    NSString *onlyType = [onlyBlock[@"type"] isKindOfClass:[NSString class]]
                        ? onlyBlock[@"type"]
                        : nil;
                    BOOL hasNonemptyTitle = editTitleBlockHasText(onlyBlock);
                    if (![onlyType isEqualToString:@"title"] || !hasNonemptyTitle) {
                        failWithCode(
                            @"title_invariant",
                            @"A note's title can't be empty; replace it with one title block that has text"
                        );
                    }
                } else {
                    for (NSDictionary *block in replacement[@"value"]) {
                        if ([block[@"type"] isEqualToString:@"title"]) {
                            failWithCode(
                                @"title_invariant",
                                @"Body block replacement cannot introduce a title block"
                            );
                        }
                    }
                }
            }
            if ([replacement[@"kind"] isEqualToString:@"blocks"] &&
                [target[@"kind"] isEqualToString:@"text"]) {
                NSRange paragraphRange = [target[@"paragraphRange"] rangeValue];
                NSUInteger paragraphStart = 0;
                NSUInteger paragraphEnd = 0;
                NSUInteger contentsEnd = 0;
                [snapshot.string getParagraphStart:&paragraphStart
                                                end:&paragraphEnd
                                        contentsEnd:&contentsEnd
                                           forRange:paragraphRange];
                if (paragraphStart != paragraphRange.location ||
                    contentsEnd != NSMaxRange(paragraphRange)) {
                    failWithCode(
                        @"selector_conflict",
                        @"Whole-paragraph target no longer matches its native paragraph"
                    );
                }
                if (paragraphEnd > contentsEnd) {
                    // Consume the existing newline with the paragraph. The
                    // prepared replacement rebuilds it only when it contains
                    // blocks, which prevents stale styled rows after replace
                    // and ghost blank rows after delete.
                    target[@"range"] = [NSValue valueWithRange:
                        NSMakeRange(paragraphStart, paragraphEnd - paragraphStart)];
                    target[@"blockRebuildsTerminator"] = @YES;
                }
            }
            if ([target[@"kind"] isEqualToString:@"text"]) {
                NSRange paragraphRange = [target[@"paragraphRange"] rangeValue];
                // Read the title the way the text selector classified it.
                id paragraphStyle = paragraphRange.length
                    ? editParagraphStyleForRange(
                        snapshot,
                        paragraphRange,
                        [snapshot.string paragraphRangeForRange:paragraphRange]
                    )
                    : nil;
                if (paragraphStyleValue(paragraphStyle) == kTTStyleTitle &&
                    [replacement[@"kind"] isEqualToString:@"text"] &&
                    [(NSString *)replacement[@"value"] length] == 0) {
                    failWithCode(
                        @"title_invariant",
                        @"A note's title can't be empty"
                    );
                }
            }
            target[@"operationIndex"] = @(operationIndex);
            target[@"replacement"] = replacement;
            BOOL canPrepareWithoutMutation =
                ![replacement[@"requiresMaterialization"] boolValue] &&
                [replacement[@"attachmentCount"] unsignedIntegerValue] == 0;
            if (canPrepareWithoutMutation) {
                NSString *prepareError = nil;
                NSDictionary *prepared = editPrepareTargetReplacement(
                    replacement, target, snapshot, note, NO, NULL, &prepareError
                );
                if (!prepared) {
                    failWithCode(@"invalid_request", prepareError ?: @"Could not prepare replacement");
                }
                target[@"prepared"] = prepared;
            }
            if ([target[@"kind"] isEqualToString:@"attachment"]) {
                operationRemovals += 1;
            }
            [allTargets addObject:target];
        }

        NSUInteger operationCreations =
            [replacement[@"attachmentCount"] unsignedIntegerValue] * resolved.count;
        plannedAttachmentCreations += operationCreations;
        plannedAttachmentRemovals += operationRemovals;
        NSMutableDictionary *operationSummary = [NSMutableDictionary dictionaryWithDictionary:@{
            @"index": @(operationIndex),
            @"op": operationOp ?: @"",
            @"selectorKind": selector[@"kind"] ?: @"",
            @"expectedCount": expectedCount,
            @"matchedCount": @(resolved.count),
            @"replacementKind": replacement[@"kind"],
            @"plannedAttachmentCreations": @(operationCreations),
            @"plannedAttachmentRemovals": @(operationRemovals),
        }];
        // Echoed only when the request set it.
        if ([selectorKind isEqualToString:@"text"]) {
            if ([selector[@"match"] isKindOfClass:[NSString class]]) {
                operationSummary[@"match"] = selector[@"match"];
            }
            if (selector[@"occurrence"] != nil) {
                operationSummary[@"occurrence"] = selector[@"occurrence"];
            }
        }
        if ([selectorKind isEqualToString:@"blank"] ||
            [selectorKind isEqualToString:@"styled"]) {
            operationSummary[@"style"] = selector[@"style"] ?: @"";
            if (selector[@"occurrence"] != nil) {
                operationSummary[@"occurrence"] = selector[@"occurrence"];
            }
        }
        [operationSummaries addObject:operationSummary];
    }
    editRejectOverlappingTargets(allTargets);

    NSMutableDictionary *baseResponse = [NSMutableDictionary dictionaryWithDictionary:@{
        @"schemaVersion": @1,
        @"identifier": identifier,
        @"revisionBefore": revisionBefore,
        @"operationCount": @(operations.count),
        @"matchedCount": @(allTargets.count),
        @"plannedAttachmentCreations": @(plannedAttachmentCreations),
        @"plannedAttachmentRemovals": @(plannedAttachmentRemovals),
        @"operations": operationSummaries,
    }];
    if (requireNonSystemPaperValue != nil) {
        baseResponse[@"requiredNonSystemPaper"] = @(requireNonSystemPaper);
    }
    BOOL allPrepared = YES;
    for (NSDictionary *target in allTargets) {
        if (!target[@"prepared"]) {
            allPrepared = NO;
            break;
        }
    }
    // Text selectors cannot quote a glyph, blank selectors refuse glyph
    // paragraphs, styled selectors only anchor inserts, and attachment
    // selectors refuse inline tokens, so no replace range should reach a
    // token glyph. Prove it rather than rely on it: deleting a glyph would
    // leave its ICInlineAttachment record alive and unmarked.
    for (NSDictionary *target in allTargets) {
        if ([target[@"kind"] isEqualToString:@"insert"]) {
            continue;
        }
        if (editRangeContainsInlineToken(snapshot, [target[@"range"] rangeValue])) {
            failWithCode(
                @"protected_attachment",
                @"An edit operation would delete a native tag, mention, note link, or divider token"
            );
        }
    }
    BOOL wouldChange = YES;
    if (allPrepared && plannedAttachmentRemovals == 0) {
        NSMutableAttributedString *expectedPlan = editExpectedSnapshot(snapshot, allTargets);
        NSString *beforeDigest = editSemanticAttributedDigest(snapshot);
        NSString *afterDigest = editSemanticAttributedDigest(expectedPlan);
        wouldChange = !(beforeDigest.length && [beforeDigest isEqualToString:afterDigest]);
    }
    baseResponse[@"wouldChange"] = @(wouldChange);
    if (dryRun) {
        baseResponse[@"status"] = @"planned";
        baseResponse[@"dryRun"] = @YES;
        output(baseResponse);
        return;
    }

    if (!wouldChange) {
            baseResponse[@"status"] = @"ok";
            baseResponse[@"outcome"] = @"unchanged";
            baseResponse[@"dryRun"] = @NO;
            baseResponse[@"changed"] = @NO;
            baseResponse[@"revisionAfter"] = revisionBefore;
            baseResponse[@"createdAttachmentCount"] = @0;
            baseResponse[@"removedAttachmentCount"] = @0;
            output(baseResponse);
            return;
    }

    NSMutableArray *allNewAttachments = [NSMutableArray array];
    NSMutableArray *allLinkAttachments = [NSMutableArray array];
    NSMutableArray<NSURL *> *allLinkURLs = [NSMutableArray array];
    NSMutableArray<NSDictionary *> *allFileExpectations = [NSMutableArray array];
    NSString *stagingDirectory = nil;
    BOOL editing = NO;
    BOOL committed = NO;

    @try {
        for (NSMutableDictionary *target in allTargets) {
            if (target[@"prepared"]) {
                continue;
            }
            NSString *prepareError = nil;
            NSDictionary *prepared = editPrepareTargetReplacement(
                target[@"replacement"],
                target,
                snapshot,
                note,
                YES,
                &stagingDirectory,
                &prepareError
            );
            if (!prepared) {
                editRollbackAndFail(
                    moc, note, editing, stagingDirectory, @"materialization_failed",
                    prepareError ?: @"Could not materialize replacement blocks"
                );
            }
            target[@"prepared"] = prepared;
            [allNewAttachments addObjectsFromArray:prepared[@"attachments"] ?: @[]];
            [allLinkAttachments addObjectsFromArray:prepared[@"linkAttachments"] ?: @[]];
            [allLinkURLs addObjectsFromArray:prepared[@"linkURLs"] ?: @[]];
            [allFileExpectations addObjectsFromArray:prepared[@"fileExpectations"] ?: @[]];
        }

        if (gCopyStoreDir.length &&
            [[[[NSProcessInfo processInfo] environment]
                objectForKey:@"NOTESCTL_EDIT_TEST_FAIL_AFTER_MATERIALIZATION"]
                isEqualToString:@"1"]) {
            editRollbackAndFail(
                moc,
                note,
                editing,
                stagingDirectory,
                @"materialization_failed",
                @"Injected failure after attachment materialization"
            );
        }

        NSUInteger linkPreviewCount = MIN(allLinkAttachments.count, allLinkURLs.count);
        for (NSUInteger index = 0; index < linkPreviewCount; index++) {
            (void)populateLinkPreview(allLinkAttachments[index], allLinkURLs[index]);
        }

        NSMutableAttributedString *expected = editExpectedSnapshot(snapshot, allTargets);
        NCInstanceVoid0(note, @selector(beginEditing));
        editing = YES;
        for (NSDictionary *target in editTargetsDescending(allTargets)) {
            NSRange range = [target[@"range"] rangeValue];
            NSAttributedString *replacement = target[@"prepared"][@"attributed"];
            NCInstanceVoidReplaceRange(
                mergeable,
                @selector(replaceCharactersInRange:withAttributedString:),
                range,
                replacement ?: [[NSAttributedString alloc] initWithString:@""]
            );
        }
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        editing = NO;
        NSMutableArray<NSString *> *newAttachmentIDs = [NSMutableArray array];
        NSMutableDictionary<NSString *, NSString *> *newAttachmentUTIs =
            [NSMutableDictionary dictionary];
        NSMutableDictionary<NSString *, NSDictionary *> *fileExpectationsByID =
            [NSMutableDictionary dictionary];
        for (NSDictionary *expectation in allFileExpectations) {
            NSString *attachmentID = expectation[@"identifier"];
            if (attachmentID.length) {
                fileExpectationsByID[attachmentID] = expectation;
            }
        }
        for (id attachment in allNewAttachments) {
            NSString *attachmentID = objectIdentifier(attachment);
            NSString *uti = NCInstance0(attachment, @selector(typeUTI));
            if (!attachmentID.length || !editAttachmentOwnedByNote(attachment, note) ||
                editGlyphCount(expected, attachmentID, uti) != 1) {
                editRollbackAndFail(
                    moc, note, editing, stagingDirectory, @"materialization_failed",
                    @"New attachment failed ownership or glyph verification before save"
                );
            }
            NSDictionary *fileExpectation = fileExpectationsByID[attachmentID];
            if (fileExpectation) {
                NSString *fileError = nil;
                if (!editVerifyFileAttachment(
                        attachment, fileExpectation, NO, &fileError)) {
                    editRollbackAndFail(
                        moc,
                        note,
                        editing,
                        stagingDirectory,
                        @"materialization_failed",
                        fileError ?: @"New file attachment failed media verification"
                    );
                }
            }
            [newAttachmentIDs addObject:attachmentID];
            if ([uti isKindOfClass:[NSString class]] && uti.length) {
                newAttachmentUTIs[attachmentID] = uti;
            }
            bumpCloudChangeCount(attachment, @"notesctl edit");
        }

        NSMutableArray<NSString *> *removedAttachmentIDs = [NSMutableArray array];
        for (NSDictionary *target in allTargets) {
            id oldAttachment = target[@"attachment"];
            if (!oldAttachment) {
                continue;
            }
            NSString *oldID = target[@"attachmentIdentifier"];
            if (!editAttachmentOwnedByNote(oldAttachment, note) ||
                editGlyphCount(expected, oldID, nil) != 0) {
                editRollbackAndFail(
                    moc, note, editing, stagingDirectory, @"attachment_conflict",
                    @"Displaced attachment ownership or glyph state changed before tombstoning"
                );
            }
            if (NCResponds(oldAttachment, @selector(updateMarkedForDeletionStateAttachmentIsInUse:))) {
                NCInstanceVoidBOOL(
                    oldAttachment,
                    @selector(updateMarkedForDeletionStateAttachmentIsInUse:),
                    NO
                );
            }
            NCInstanceVoid0(oldAttachment, @selector(markForDeletion));
            if (!objectMarkedForDeletion(oldAttachment)) {
                editRollbackAndFail(
                    moc, note, editing, stagingDirectory, @"attachment_cleanup_failed",
                    @"Displaced attachment did not enter the tombstoned state"
                );
            }
            [removedAttachmentIDs addObject:oldID];
        }

        editRegenerateNote(note);
        stampNoteDates(note, NO);
        NSError *saveError = nil;
        if (!editSaveOnce(moc, &saveError)) {
            BOOL conflict = saveError.userInfo[NSPersistentStoreSaveConflictsErrorKey] != nil ||
                saveError.userInfo[@"conflictList"] != nil;
            editRollbackAndFail(
                moc, note, editing, stagingDirectory,
                conflict ? guardedSaveConflictCode() : @"save_failed",
                saveError.localizedDescription ?: @"Could not save edit transaction"
            );
        }
        committed = YES;

        if (gCopyStoreDir.length &&
            [[[[NSProcessInfo processInfo] environment]
                objectForKey:@"NOTESCTL_EDIT_TEST_THROW_AFTER_SAVE"]
                isEqualToString:@"1"]) {
            [NSException raise:@"NotesctlInjectedPostSaveFailure"
                        format:@"Injected failure after edit save"];
        }

        NSDictionary *verified = editVerifyCommittedResult(
            identifier,
            expected,
            removedAttachmentIDs,
            newAttachmentIDs,
            newAttachmentUTIs,
            fileExpectationsByID
        );
        NSString *verificationError = [verified[@"error"] isKindOfClass:[NSString class]]
            ? verified[@"error"]
            : nil;
        if (verificationError.length) {
            editRemoveStagingDirectory(stagingDirectory, nil);
            editFailAfterCommit(verificationError, identifier, revisionBefore);
        }

        NSString *cleanupError = nil;
        if (!editRemoveStagingDirectory(stagingDirectory, &cleanupError)) {
            editFailAfterCommit(
                cleanupError ?: @"Could not remove attachment staging after save",
                identifier,
                revisionBefore
            );
        }
        stagingDirectory = nil;
        baseResponse[@"status"] = @"updated";
        baseResponse[@"dryRun"] = @NO;
        baseResponse[@"changed"] = @YES;
        baseResponse[@"revisionAfter"] = verified[@"revisionAfter"];
        baseResponse[@"attributedDigest"] = verified[@"attributedDigest"];
        baseResponse[@"createdAttachmentCount"] = @(newAttachmentIDs.count);
        baseResponse[@"removedAttachmentCount"] = @(removedAttachmentIDs.count);
        baseResponse[@"createdAttachmentIdentifiers"] = newAttachmentIDs;
        baseResponse[@"removedAttachmentIdentifiers"] = removedAttachmentIDs;
        output(baseResponse);
    } @catch (NSException *exception) {
        NSString *exceptionMessage = [NSString stringWithFormat:
            @"Native edit exception: %@", exception.reason ?: exception.name];
        if (committed) {
            editRemoveStagingDirectory(stagingDirectory, nil);
            editFailAfterCommit(exceptionMessage, identifier, revisionBefore);
            return;
        }
        editRollbackAndFail(
            moc,
            note,
            editing,
            stagingDirectory,
            @"edit_failed",
            exceptionMessage
        );
    }
}

static NSSet<NSString *> *privateAllowedActions(void) {
    static NSSet<NSString *> *actions = nil;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        actions = [NSSet setWithArray:@[
            @"capabilities",
            @"create_note",
            @"set_pinned",
            @"move_note",
            @"delete_note",
            @"create_folder",
            @"rename_folder",
            @"add_tags",
            @"remove_tags",
            @"add_table",
            @"add_url_attachment",
            @"add_paper",
            @"add_attachment",
            @"add_checklist",
            @"set_checklist_item",
            @"set_rich_body",
            @"append_rich",
            @"create_smart_folder",
            @"delete_smart_folder",
            @"delete_folder",
            @"get_transcript",
            @"compose_note",
            @"edit_note",
            @"dump_attributes",
            @"highlight_text",
            @"add_link",
            @"add_section_link",
            @"list_paragraphs",
            @"set_paragraph_uuid",
        ]];
    });
    return actions;
}

int main(int argc, const char *argv[]) {
    (void)argc;
    (void)argv;

    @autoreleasepool {
        // Read stdin incrementally with a hard cap so oversized input cannot OOM us.
        NSFileHandle *stdinHandle = [NSFileHandle fileHandleWithStandardInput];
        NSMutableData *input = [NSMutableData data];
        while (true) {
            NSData *chunk = [stdinHandle readDataOfLength:65536];
            if (chunk.length == 0) {
                break;
            }
            if (input.length + chunk.length > kMaxInputBytes) {
                failWithCode(@"input_too_large", @"Input exceeds 8 MiB limit");
            }
            [input appendData:chunk];
        }
        if (input.length == 0) {
            failWithCode(@"invalid_json", @"No input on stdin");
        }

        NSError *jsonError = nil;
        id json = [NSJSONSerialization JSONObjectWithData:input options:0 error:&jsonError];
        if (![json isKindOfClass:[NSDictionary class]]) {
            failWithCode(@"invalid_json", jsonError.localizedDescription ?: @"Invalid JSON");
        }
        NSDictionary *cmd = (NSDictionary *)json;
        id actionValue = cmd[@"action"];
        if (actionValue != nil && ![actionValue isKindOfClass:[NSString class]]) {
            failWithCode(@"unknown_action", @"Unknown action");
        }
        NSString *action = (NSString *)actionValue;

        if ([action isEqualToString:@"protocol_version"]) {
            NSArray<NSString *> *supportedActions =
                [[privateAllowedActions() allObjects] sortedArrayUsingSelector:@selector(compare:)];
            output(@{
                @"status": @"ok",
                @"protocolVersion": @(NOTESCTL_PRIVATE_PROTOCOL_VERSION),
                @"supportedActions": supportedActions,
                @"supportedActionsScope": @"protocol",
            });
            return 0;
        }

        NSSet<NSString *> *allowedActions = privateAllowedActions();
        if (![action isKindOfClass:[NSString class]] || ![allowedActions containsObject:action]) {
            failWithCode(@"unknown_action", @"Unknown action");
        }

        // Runtime support is separate from protocol support. Reject Golden
        // Gate-only authoring before copy-store setup, context initialization,
        // scope validation, helper fallbacks, or any Notes mutation.
        validateAddPaperSource(action, cmd);
        requireRuntimeFeatureForAction(action);

        @try {
            if ([action isEqualToString:@"capabilities"]) {
                handleCapabilities();
                return 0;
            }

            // Every action aimed at a copy uses the same canonical, identity-
            // pinned DB and asset root.
            if (alternateStoreOverride().length) {
                gValidatedPrivateStorePath = [requireExplicitPrivateCopyStore() copy];
                installCopyStoreRedirectsIfNeeded();
            }

            requireContext();
            id context = sharedNoteContext();
            validateScopeGuard(action, cmd, context);

            if ([action isEqualToString:@"create_note"]) {
                handleCreateNote(cmd, context);
            } else if ([action isEqualToString:@"set_pinned"]) {
                handleSetPinned(cmd, context);
            } else if ([action isEqualToString:@"move_note"]) {
                handleMoveNote(cmd, context);
            } else if ([action isEqualToString:@"delete_note"]) {
                handleDeleteNote(cmd, context);
            } else if ([action isEqualToString:@"create_folder"]) {
                handleCreateFolder(cmd, context);
            } else if ([action isEqualToString:@"rename_folder"]) {
                handleRenameFolder(cmd, context);
            } else if ([action isEqualToString:@"add_table"]) {
                handleAddTable(cmd, context);
            } else if ([action isEqualToString:@"add_url_attachment"]) {
                handleAddURLAttachment(cmd, context);
            } else if ([action isEqualToString:@"add_paper"]) {
                handleAddPaper(cmd, context);
            } else if ([action isEqualToString:@"add_attachment"]) {
                handleAddAttachment(cmd, context);
            } else if ([action isEqualToString:@"add_checklist"]) {
                handleAddChecklist(cmd, context);
            } else if ([action isEqualToString:@"set_checklist_item"]) {
                handleSetChecklistItem(cmd, context);
            } else if ([action isEqualToString:@"set_rich_body"] || [action isEqualToString:@"append_rich"]) {
                handleRichMarkdownAction(action, cmd, context);
            } else if ([action isEqualToString:@"create_smart_folder"]) {
                handleCreateSmartFolder(cmd, context);
            } else if ([action isEqualToString:@"delete_smart_folder"]) {
                handleDeleteSmartFolder(cmd, context);
            } else if ([action isEqualToString:@"delete_folder"]) {
                handleDeleteFolder(cmd, context);
            } else if ([action isEqualToString:@"get_transcript"]) {
                handleGetTranscript(cmd, context);
            } else if ([action isEqualToString:@"compose_note"]) {
                handleComposeNote(cmd, context);
            } else if ([action isEqualToString:@"edit_note"]) {
                handleEditNote(cmd, context);
            } else if ([action isEqualToString:@"dump_attributes"]) {
                handleDumpAttributes(cmd, context);
            } else if ([action isEqualToString:@"highlight_text"]) {
                handleHighlightText(cmd, context);
            } else if ([action isEqualToString:@"add_link"]) {
                handleAddLink(cmd, context);
            } else if ([action isEqualToString:@"add_section_link"]) {
                handleAddSectionLink(cmd, context);
            } else if ([action isEqualToString:@"list_paragraphs"]) {
                handleListParagraphs(cmd, context);
            } else if ([action isEqualToString:@"set_paragraph_uuid"]) {
                handleSetParagraphUUID(cmd, context);
            } else if ([action isEqualToString:@"add_tags"] || [action isEqualToString:@"remove_tags"]) {
                handleTagMutation(action, cmd, context);
            }
        } @catch (NSException *exception) {
            failException(@"NotesShared exception", exception);
        }
    }
    return 0;
}
