"""Checks on notesctl-private.m that the behavior suite cannot make.

tests/test_private_integration_regressions.py drives the compiled helper
against a throwaway store and is the first place for a new test. What stays
here is of three kinds: harnesses that compile the helper with a replacement
`main` to call one function directly, a build flag, and a few properties of
the source that no run can show (an API that must stay unused, an exact
`objc_msgSend` signature, a check that must sit next to a launch).
"""

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from notesctl import read_broker


ROOT = Path(__file__).parents[1]
SOURCE = (ROOT / "notesctl-private.m").read_text(encoding="utf-8")
INSTALL_SOURCE = (ROOT / "scripts/build_payload.sh").read_text(encoding="utf-8")


def _function_body(signature: str) -> str:
    start = SOURCE.index(signature)
    opening_brace = SOURCE.index("{", start)
    depth = 0
    for index in range(opening_brace, len(SOURCE)):
        if SOURCE[index] == "{":
            depth += 1
        elif SOURCE[index] == "}":
            depth -= 1
            if depth == 0:
                return SOURCE[opening_brace + 1 : index]
    raise AssertionError(f"unterminated function: {signature}")


def test_private_helper_never_auto_executes_paperkit_creator_from_shared_tmp():
    binary_lookup = _function_body("static NSString *paperKitCreateBinaryPath(void)")

    assert 'NOTESCTL_PAPERKIT_CREATE_PATH' in binary_lookup
    assert '"/tmp/' not in binary_lookup


def test_hosted_environment_points_the_helper_at_the_sealed_paperkit_creator(tmp_path):
    runtime = tmp_path / "Host.app/Contents/Resources/CapabilityRuntime"
    hosted_runtime = read_broker.HostedRuntime(
        archive_fd=99,
        expected_cdhash="0" * 40,
        runtime=runtime,
        app=tmp_path / "Host.app",
    )
    environment = read_broker._service_environment(
        tmp_path / "broker.sock", hosted_runtime
    )

    assert environment["NOTESCTL_CAPABILITY_HOST_ACTIVE"] == "1"
    assert environment["NOTESCTL_CAPABILITY_RUNTIME"] == str(runtime)
    assert environment["NOTESCTL_CAPABILITY_HOST_CDHASH"] == "0" * 40
    assert environment["NOTESCTL_CAPABILITY_HOST_APP"] == str(hosted_runtime.app)
    assert environment["NOTESCTL_PAPERKIT_CREATE_PATH"] == str(
        runtime / "bin/notesctl-paperkit-create"
    )
    assert "NOTESCTL_PAPERKIT_CREATE_LIBRARY" not in environment
    assert "NOTESCTL_PASTEBOARD_PATH" not in environment


def test_hosted_paperkit_creator_is_verified_strictly_and_right_before_launch():
    # The harness below shows that a re-signed host is refused. It cannot show
    # which validation flags are set, or that the check sits beside the launch
    # with no room for the file to be swapped in between.
    verification = _function_body("static NSString *verifiedSealedCapabilityPath(")
    create = _function_body("static NSDictionary *callPaperKitCreate(")

    for flag in ("kSecCSCheckAllArchitectures", "kSecCSStrictValidate", "kSecCSCheckNestedCode"):
        assert flag in verification
    native_verify = "verifiedSealedCapabilityPath("
    assert create.index(native_verify) < create.index("[task launch]")
    assert create.index("[task launch]") - create.index(native_verify) < 800


def test_private_helper_build_links_security_framework():
    private_build = INSTALL_SOURCE[INSTALL_SOURCE.index('# --- Deep write helper'):]
    private_build = private_build[:private_build.index('# --- PencilKit helper')]
    assert '-framework Security' in private_build


@pytest.mark.skipif(sys.platform != "darwin", reason="Security.framework is macOS-only")
def test_native_host_verifier_preserves_app_only_direct_and_rejects_valid_resign(
    tmp_path,
):
    clang = shutil.which("clang")
    codesign = shutil.which("codesign")
    assert clang and codesign
    canonical_temp = os.path.realpath(tmp_path)
    if canonical_temp.startswith(("/private/tmp/", "/private/var/")):
        canonical_temp = canonical_temp.removeprefix("/private")
    tmp_path = Path(canonical_temp)

    app = tmp_path / "Host.app"
    contents = app / "Contents"
    macos = contents / "MacOS"
    runtime = contents / "Resources" / "CapabilityRuntime"
    target = runtime / "bin" / "notesctl-paperkit-create"
    macos.mkdir(parents=True)
    target.parent.mkdir(parents=True)
    host_source = tmp_path / "host.c"
    host_source.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    host_binary = macos / "Host"
    subprocess.run([clang, "-O", "-o", host_binary, host_source], check=True)
    shutil.copy2(host_binary, target)
    plist = {
        "CFBundleIdentifier": "test.notesctl.private-host",
        "CFBundleExecutable": "Host",
        "CFBundleName": "Host",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1",
    }
    with (contents / "Info.plist").open("wb") as stream:
        plistlib.dump(plist, stream)
    subprocess.run([codesign, "--force", "--sign", "-", target], check=True)
    subprocess.run([codesign, "--force", "--deep", "--sign", "-", app], check=True)

    helper_source = str(ROOT / "notesctl-private.m")
    harness_source = tmp_path / "verify-host.m"
    harness_source.write_text(
        "#define main notesctl_private_original_main\n"
        f'#include "{helper_source}"\n'
        "#undef main\n"
        "int main(int argc, char **argv) {\n"
        "  @autoreleasepool {\n"
        "    if (argc == 2 && strcmp(argv[1], \"direct\") == 0) {\n"
        "      return paperKitCreateBinaryPath().length ? 0 : 1;\n"
        "    }\n"
        "    NSString *verified = verifiedSealedCapabilityPath(\n"
        '      @"NOTESCTL_PAPERKIT_CREATE_PATH", @"bin", '
        '@"notesctl-paperkit-create", YES);\n'
        "    return verified.length ? 0 : 1;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    harness = tmp_path / "verify-host"
    subprocess.run(
        [
            clang,
            "-fobjc-arc",
            "-O",
            "-framework",
            "Foundation",
            "-framework",
            "AppKit",
            "-framework",
            "CoreData",
            "-framework",
            "LinkPresentation",
            "-framework",
            "PencilKit",
            "-framework",
            "PaperKit",
            "-framework",
            "Security",
            "-o",
            harness,
            harness_source,
        ],
        check=True,
    )

    def cdhash() -> str:
        identity = subprocess.run(
            [codesign, "--display", "--verbose=4", app],
            text=True,
            capture_output=True,
            check=True,
        )
        match = re.search(r"(?:^|\n)CDHash=([0-9A-Fa-f]{40})(?:\n|$)", identity.stderr)
        assert match
        return match.group(1).lower()

    original_cdhash = cdhash()
    environment = {
        **os.environ,
        "NOTESCTL_CAPABILITY_HOST_ACTIVE": "1",
        "NOTESCTL_CAPABILITY_RUNTIME": str(runtime),
        "NOTESCTL_CAPABILITY_HOST_CDHASH": original_cdhash,
        "NOTESCTL_CAPABILITY_HOST_APP": str(app),
        "NOTESCTL_PAPERKIT_CREATE_PATH": str(target),
    }

    direct_environment = environment.copy()
    for key in (
        "NOTESCTL_CAPABILITY_HOST_ACTIVE",
        "NOTESCTL_CAPABILITY_RUNTIME",
        "NOTESCTL_CAPABILITY_HOST_CDHASH",
        "NOTESCTL_CAPABILITY_HOST_APP",
    ):
        direct_environment.pop(key)
    assert (
        subprocess.run(
            [harness, "direct"], env=direct_environment, check=False
        ).returncode
        == 0
    )

    app_only_environment = {
        **direct_environment,
        "NOTESCTL_CAPABILITY_HOST_APP": str(app),
    }
    assert (
        subprocess.run(
            [harness, "direct"], env=app_only_environment, check=False
        ).returncode
        == 0
    )

    assert subprocess.run([harness], env=environment, check=False).returncode == 0

    partial_environment = environment.copy()
    partial_environment.pop("NOTESCTL_CAPABILITY_HOST_APP")
    assert subprocess.run([harness], env=partial_environment, check=False).returncode == 1

    # Any one host variable turns the direct lookup off, so a half-set host
    # environment cannot fall back to an unverified creator.
    for key in (
        "NOTESCTL_CAPABILITY_HOST_ACTIVE",
        "NOTESCTL_CAPABILITY_RUNTIME",
        "NOTESCTL_CAPABILITY_HOST_CDHASH",
    ):
        half_set = {**direct_environment, key: environment[key]}
        assert (
            subprocess.run([harness, "direct"], env=half_set, check=False).returncode == 1
        ), key

    wrong_app_environment = {**environment, "NOTESCTL_CAPABILITY_HOST_APP": str(app) + ".old"}
    assert subprocess.run([harness], env=wrong_app_environment, check=False).returncode == 1

    host_source.write_text("int main(void) { return 7; }\n", encoding="utf-8")
    subprocess.run([clang, "-O", "-o", target, host_source], check=True)
    subprocess.run([codesign, "--force", "--sign", "-", target], check=True)
    subprocess.run([codesign, "--force", "--deep", "--sign", "-", app], check=True)
    subprocess.run(
        [codesign, "--verify", "--deep", "--strict", app],
        check=True,
    )
    assert cdhash() != original_cdhash
    assert subprocess.run([harness], env=environment, check=False).returncode == 1


def test_regenerate_and_save_passes_bools_not_strings():
    # regenerateTitle:snippet:isNewNote: takes three BOOLs (B28@0:8B16B20B24):
    # "regenerate title?", "regenerate snippet?", "is new note?". Routing
    # NSString pointers through the id-typed trampolines fed pointer low bytes
    # to BOOL parameters, so regeneration ran (or not) at random.
    body = _function_body("static void regenerateAndSaveNote(id note, id context)")
    assert "(void (*)(id, SEL, BOOL, BOOL, BOOL))objc_msgSend" in body
    assert "(void (*)(id, SEL, BOOL, BOOL))objc_msgSend" in body
    for forbidden in ("NCInstanceVoid3", "NCInstanceVoid2", "trimmedTitle"):
        assert forbidden not in body, f"regenerateAndSaveNote must not use {forbidden}"


def test_attachment_factories_use_exact_primitive_signatures():
    # The BOOLs here switch analytics and regulatory logging off. Sent through
    # an id-typed call they would be read from a pointer's low byte, which no
    # test of the saved attachment can see.
    data_factory = _function_body("static id NCCreateDataAttachment(")
    assert "typedef id (*Fn)(id, SEL, id, id, id, BOOL, BOOL, BOOL);" in data_factory
    assert data_factory.count("NO") >= 2

    drawing_factory = _function_body("static id NCCreateClassicDrawingAttachment(")
    assert "(id (*)(id, SEL, BOOL))objc_msgSend" in drawing_factory


_PRIVATE_HARNESS_FRAMEWORKS = (
    "Foundation", "AppKit", "CoreData", "LinkPresentation", "PencilKit",
    "PaperKit", "Security",
)


def _build_private_harness(tmp_path: Path, main_body: str, prelude: str = "") -> Path:
    """Compile notesctl-private.m with a replacement main; return the binary.

    `prelude` holds test-only declarations placed before the new main, whose
    body can read `argc` and `argv`.
    """
    clang = shutil.which("clang")
    assert clang
    harness_source = tmp_path / "harness.m"
    harness_source.write_text(
        "#define main notesctl_private_original_main\n"
        f'#include "{ROOT / "notesctl-private.m"}"\n'
        "#undef main\n"
        f"{prelude}\n"
        "int main(int argc, char **argv) {\n"
        "  @autoreleasepool {\n"
        f"{main_body}\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    harness = tmp_path / "harness"
    command = [clang, "-fobjc-arc", "-O"]
    for framework in _PRIVATE_HARNESS_FRAMEWORKS:
        command += ["-framework", framework]
    subprocess.run(command + ["-o", harness, harness_source], check=True)
    return harness


def _run_private_harness(
    tmp_path: Path, main_body: str, prelude: str = ""
) -> subprocess.CompletedProcess:
    """Compile notesctl-private.m with a replacement main and run it once."""
    harness = _build_private_harness(tmp_path, main_body, prelude)
    return subprocess.run([harness], capture_output=True, text=True, check=False)


# Test-only helpers for harnesses that need Core Data objects: an in-memory
# store built from NotesShared's own model, never the Notes library.
_IN_MEMORY_STORE_PRELUDE = """
static NSManagedObjectContext *harnessInMemoryContext(void) {
    if (!loadNotesSharedFramework()) { return nil; }
    NSPersistentStoreCoordinator *psc = [[NSPersistentStoreCoordinator alloc]
        initWithManagedObjectModel:notesManagedObjectModel()];
    if (![psc addPersistentStoreWithType:NSInMemoryStoreType configuration:nil
                                     URL:nil options:nil error:nil]) {
        return nil;
    }
    NSManagedObjectContext *moc = [[NSManagedObjectContext alloc]
        initWithConcurrencyType:NSMainQueueConcurrencyType];
    moc.persistentStoreCoordinator = psc;
    return moc;
}

static id harnessInsert(NSManagedObjectContext *moc, NSString *entity, NSDictionary *values) {
    NSManagedObject *object = [NSEntityDescription
        insertNewObjectForEntityForName:entity inManagedObjectContext:moc];
    [object setValuesForKeysWithDictionary:values];
    return object;
}
"""


@pytest.mark.skipif(sys.platform != "darwin", reason="NotesShared is macOS-only")
def test_color_run_digest_survives_the_notes_float_round_trip(tmp_path):
    # Notes stores run colors as 32-bit floats, and a run that has a color
    # reads its underline and strikethrough flags back as the integer 1. The
    # edit and attachment-preserving compose verifiers compared the request's
    # double components and YES flags with that saved copy, and reported every
    # such committed write as failed. The harness uses NotesShared's own
    # serializer; it never opens a Notes store.
    result = _run_private_harness(
        tmp_path,
        """
    if (!loadNotesSharedFramework()) { return 2; }
    NSMutableArray<NSString *> *warnings = [NSMutableArray array];
    NSAttributedString *expected = inlineAttributedForBlock(
        nil,
        @[@{
            @"text": @"Blue advisory", @"color": @"#3366FF",
            @"underline": @YES, @"strikethrough": @YES,
        }],
        warnings);
    id mergeable = newMergeableAttributedString();
    if (!expected.length || warnings.count || !mergeable) { return 3; }
    NCInstanceVoidAttributedAtIndex(
        mergeable, @selector(insertAttributedString:atIndex:), expected, 0);
    NSData *data = NCInstance0(mergeable, @selector(serialize));
    id saved = NCAllocInit2(
        [mergeable class], @selector(initWithData:replicaID:), data, [NSUUID UUID]);
    NSAttributedString *actual = mergeableAttributedStringContent(saved);
    if (![actual.string isEqualToString:expected.string]) { return 4; }
    NSString *expectedDigest = editAttributedDigest(expected);
    NSString *actualDigest = editAttributedDigest(actual);
    printf("%s\\n%s\\n", expectedDigest.UTF8String, actualDigest.UTF8String);
    return [expectedDigest isEqualToString:actualDigest] ? 0 : 1;""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="Objective-C runtime is macOS-only")
def test_trash_folder_is_read_back_after_the_void_create_call(tmp_path):
    # -[ICAccount createTrashFolder] returns void. An account with no Recently
    # Deleted folder yet made delete_note read that call's return register as
    # an object, which crashes or trashes the note into an arbitrary object.
    # The fake account leaves a non-object in x0 when its create call returns.
    result = _run_private_harness(
        tmp_path,
        """
    FakeTrashAccount *account = [FakeTrashAccount new];
    FakeTrashNote *note = [FakeTrashNote new];
    note.account = account;
    id trash = trashFolderForNote(note);
    return trash && trash == account.trash && account.createCount == 1 ? 0 : 1;""",
        prelude="""
__attribute__((noinline)) static uintptr_t fake_trash_register_value(void) {
    return 1;
}

@interface FakeTrashAccount : NSObject
@property (nonatomic, strong) id trash;
@property (nonatomic) NSUInteger createCount;
@end

@implementation FakeTrashAccount
- (id)trashFolder {
    return self.trash;
}
- (void)createTrashFolder {
    self.trash = [NSObject new];
    self.createCount += 1;
    (void)fake_trash_register_value();
}
@end

@interface FakeTrashNote : NSObject
@property (nonatomic, strong) id account;
@end

@implementation FakeTrashNote
@end
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="AppKit is macOS-only")
def test_run_colors_reject_partial_hex(tmp_path):
    # NSScanner accepted "#12345g" as #012345 and "#fgh" as blue, so the
    # helper's own run validator let malformed colors through.
    result = _run_private_harness(
        tmp_path,
        """
    for (NSString *bad in @[@"#12345g", @"#1zzzzz", @"#0x1234", @"# 12345", @"#fgh"]) {
        if (colorFromHexString(bad)) { printf("accepted %s\\n", bad.UTF8String); return 1; }
    }
    for (NSString *good in @[@"#3366FF", @"3366ff", @"#abc"]) {
        if (!colorFromHexString(good)) { printf("rejected %s\\n", good.UTF8String); return 1; }
    }
    return 0;""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_paragraph_uuid_postsave_failure_reports_the_committed_write():
    # regenerateAndSaveNote has committed before the read-back runs, so a
    # failed check must not look like a write that never happened.
    body = _function_body(
        "static void handleSetParagraphUUID(NSDictionary *cmd, id context)"
    )
    readback = body[body.index("regenerateAndSaveNote(note, moc);"):]
    assert 'failWithCode(@"verification_failed"' not in readback
    assert '@"committed": @YES' in readback
    assert '@"indeterminate": @YES' in readback


@pytest.mark.skipif(sys.platform != "darwin", reason="NotesShared is macOS-only")
def test_destination_folders_exclude_recently_deleted_and_deleted_folders(tmp_path):
    # An explicit identifier reached any folder, so create, move, and new
    # folder parents could land in Recently Deleted (purged after 30 days) or
    # in a folder the user had deleted (hidden) and still report success.
    harness = _build_private_harness(
        tmp_path,
        """
    NSManagedObjectContext *moc = harnessInMemoryContext();
    if (!moc) { return 2; }
    id account = harnessInsert(moc, @"ICAccount", @{ @"identifier": @"ACCOUNT-1" });
    harnessInsert(moc, @"ICFolder", @{
        @"identifier": @"FOLDER-NORMAL", @"title": @"Normal", @"account": account,
    });
    harnessInsert(moc, @"ICFolder", @{
        @"identifier": @"TrashFolder-ACCOUNT-1", @"title": @"Recently Deleted",
        @"folderType": @1, @"account": account,
    });
    harnessInsert(moc, @"ICFolder", @{
        @"identifier": @"FOLDER-DELETED", @"title": @"Gone",
        @"markedForDeletion": @YES, @"account": account,
    });
    NSError *error = nil;
    if (![moc save:&error]) { printf("seed failed: %s\\n", error.description.UTF8String); return 3; }
    id folder = resolvePhysicalDestinationFolder(@(argv[1]), nil, moc);
    printf("%s\\n", objectIdentifier(folder).UTF8String);
    return 0;""",
        prelude=_IN_MEMORY_STORE_PRELUDE,
    )

    def resolve(reference: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [harness, reference], capture_output=True, text=True, check=False
        )

    normal = resolve("FOLDER-NORMAL")
    assert normal.returncode == 0, normal.stdout + normal.stderr
    assert normal.stdout.strip() == "FOLDER-NORMAL"
    for reference in ("TrashFolder-ACCOUNT-1", "FOLDER-DELETED"):
        refused = resolve(reference)
        assert refused.returncode == 1, (reference, refused.stdout + refused.stderr)
        assert '"code":"unsupported_folder"' in refused.stdout, refused.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="Foundation Markdown is macOS-only")
def test_empty_markdown_imports_as_no_content(tmp_path):
    # `import-markdown --title Groceries` of "# Groceries" strips the matching
    # heading and sends "". Foundation parses "" to nil with no error, which
    # the helper reported as "Could not parse markdown", so the note was never
    # created.
    result = _run_private_harness(
        tmp_path,
        """
    NSAttributedString *empty = attributedStringFromMarkdown(@"");
    NSAttributedString *heading = attributedStringFromMarkdown(@"# Title");
    return empty && empty.length == 0 && [heading.string isEqualToString:@"Title"] ? 0 : 1;""",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    splice = _function_body(
        "static void spliceRichContentInNote(id note, NSAttributedString *richContent, NSString *mode)"
    )
    assert splice.index('!richContent.length && ![mode isEqualToString:@"replace"]') < splice.index(
        "noteMergeableString(note)"
    )


_PINNED_SMART_FOLDER_QUERY = (
    '{"entity":"note","type":{"and":[{"deleted":false},{"and":[{"pinned":true}]}]}}'
)


@pytest.mark.skipif(sys.platform != "darwin", reason="NotesShared is macOS-only")
def test_smart_folder_validation_leaves_no_inserted_rows(tmp_path):
    # The validator builds a throwaway smart folder. +newFolderInAccount: also
    # inserts its ICCloudState, and deleting only the folder let every smart
    # folder create or repair save an ownerless ICCloudState row.
    harness = _build_private_harness(
        tmp_path,
        """
    NSManagedObjectContext *moc = harnessInMemoryContext();
    if (!moc || argc < 2) { return 2; }
    id account = harnessInsert(moc, @"ICAccount", @{ @"identifier": @"ACCOUNT-1" });
    NSError *error = nil;
    if (![moc save:&error]) { return 3; }
    NSDictionary *validation = validateNativeSmartFolderQuery(@(argv[1]), account, moc);
    printf("%s\\n", validation.description.UTF8String);
    for (NSManagedObject *object in moc.insertedObjects) {
        printf("left inserted: %s\\n", object.entity.name.UTF8String);
    }
    return moc.insertedObjects.count == 0 ? 0 : 1;""",
        prelude=_IN_MEMORY_STORE_PRELUDE,
    )
    result = subprocess.run(
        [harness, _PINNED_SMART_FOLDER_QUERY], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="Objective-C runtime is macOS-only")
def test_scope_guard_reads_compose_mode_like_the_handler(tmp_path):
    # handleComposeNote creates when `mode` is missing or not a string. The
    # guard treated those requests as appends: it checked the note named by
    # `identifier` and skipped the destination folder the new note lands in.
    result = _run_private_harness(
        tmp_path,
        """
    NSString *note = @"3F2504E0-4F89-11D3-9A0C-0305E82C3301";
    for (id mode in @[[NSNull null], @1, @"create"]) {
        NSMutableDictionary *cmd = [@{ @"identifier": note } mutableCopy];
        cmd[@"mode"] = mode;
        if (!scopeComposeCreates(cmd) ||
            scopeReferencedNoteIdentifiers(@"compose_note", cmd).count != 0) {
            return 1;
        }
    }
    if (!scopeComposeCreates(@{ @"identifier": note })) { return 1; }
    NSDictionary *append = @{ @"identifier": note, @"mode": @"append" };
    return !scopeComposeCreates(append) &&
        [scopeReferencedNoteIdentifiers(@"compose_note", append) isEqual:@[note]] ? 0 : 1;""",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="Objective-C runtime is macOS-only")
def test_paperkit_create_child_that_skips_its_input_is_a_clean_failure(tmp_path):
    # A create helper that exits without reading stdin (a dyld failure after
    # an OS update, an early crash) made the parent's write raise SIGPIPE,
    # which killed notesctl-private with no JSON at all.
    clang = shutil.which("clang")
    assert clang
    child_source = tmp_path / "child.c"
    child_source.write_text("int main(void) { return 3; }\n", encoding="utf-8")
    child = tmp_path / "child"
    subprocess.run([clang, "-O", "-o", child, child_source], check=True)
    harness = _build_private_harness(
        tmp_path,
        """
    NSString *padding = [@"" stringByPaddingToLength:(1 << 20) withString:@"x" startingAtIndex:0];
    NCPaperKitCreateFailure failure = NCPaperKitCreateFailureNone;
    NSDictionary *result = callPaperKitCreate(@{ @"padding": padding }, &failure);
    return !result && failure == NCPaperKitCreateFailureHelperFailed ? 0 : 1;""",
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("NOTESCTL_CAPABILITY_")
    }
    environment["NOTESCTL_PAPERKIT_CREATE_PATH"] = str(child)
    result = subprocess.run(
        [harness], env=environment, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, (result.returncode, result.stdout + result.stderr)


@pytest.mark.skipif(sys.platform != "darwin", reason="NotesShared is macOS-only")
def test_text_selector_scope_classifies_a_chip_led_title_as_title(tmp_path):
    # A tag or mention chip carries no Title style of its own. Reading the
    # first character made a chip-led title count as body: `title` scope found
    # nothing there, and the default `body` scope matched title text.
    harness = _build_private_harness(
        tmp_path,
        """
    if (!loadNotesSharedFramework() || argc < 4) { return 2; }
    id title = newParagraphStyle(kTTStyleTitle, nil);
    id body = newParagraphStyle(kTTStyleBody, nil);
    NSMutableAttributedString *note = [[NSMutableAttributedString alloc] init];
    if (strcmp(argv[1], "chip") == 0) {
        [note appendAttributedString:[[NSAttributedString alloc]
            initWithString:@"\\uFFFC" attributes:@{ @"NSAttachment": [NSObject new] }]];
        [note appendAttributedString:[[NSAttributedString alloc]
            initWithString:@" Groceries\\n" attributes:@{ kTTStyleAttribute: title }]];
    } else {
        // As create_note writes it: only the title text carries the style.
        [note appendAttributedString:[[NSAttributedString alloc]
            initWithString:@"Groceries" attributes:@{ kTTStyleAttribute: title }]];
        [note appendAttributedString:[[NSAttributedString alloc] initWithString:@"\\n"]];
    }
    [note appendAttributedString:[[NSAttributedString alloc]
        initWithString:@"Milk" attributes:@{ kTTStyleAttribute: body }]];
    NSArray *matches = editResolveTextSelector(@{
        @"kind": @"text", @"text": @(argv[3]), @"scope": @(argv[2]), @"expectedCount": @1,
    }, note);
    return matches.count == 1 ? 0 : 1;""",
    )

    def select(layout: str, scope: str, text: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [harness, layout, scope, text], capture_output=True, text=True, check=False
        )

    for layout in ("chip", "plain"):
        found = select(layout, "title", "Groceries")
        assert found.returncode == 0, (layout, found.stdout + found.stderr)
        assert select(layout, "body", "Milk").returncode == 0, layout
        misplaced = select(layout, "body", "Groceries")
        assert misplaced.returncode == 1, (layout, misplaced.stdout)
        assert '"code":"selector_conflict"' in misplaced.stdout, misplaced.stdout
