// Test-only native fixture builder. Including the production helper keeps this
// binary on the exact same NotesShared model, selector wrappers, and copy-store
// boundary as the code under test without adding a hidden production action.
#define main notesctl_private_embedded_main
#include "../notesctl-private.m"
#undef main

static NSDictionary *readFixtureCommand(void) {
    NSFileHandle *handle = [NSFileHandle fileHandleWithStandardInput];
    NSMutableData *input = [NSMutableData data];
    while (YES) {
        NSData *chunk = [handle readDataOfLength:65536];
        if (!chunk.length) {
            break;
        }
        if (input.length + chunk.length > kMaxInputBytes) {
            failWithCode(@"input_too_large", @"Input exceeds 8 MiB limit");
        }
        [input appendData:chunk];
    }
    NSError *error = nil;
    id value = input.length
        ? [NSJSONSerialization JSONObjectWithData:input options:0 error:&error]
        : nil;
    if (![value isKindOfClass:[NSDictionary class]]) {
        failWithCode(
            @"invalid_json",
            error.localizedDescription ?: @"Fixture command must be a JSON object"
        );
    }
    return value;
}

static void duplicateHashtagFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSString *tag = tagDisplayTextFromRequest(command[@"tag"]);
    NSString *standardized = tag.length
        ? smartFolderStandardizedTag(tag)
        : nil;
    NSUInteger count = [command[@"count"] unsignedIntegerValue];
    if (!tag.length || !standardized.length || count < 2 || count > 8) {
        failWithCode(@"invalid_request", @"tag and count 2...8 are required");
    }
    NSDictionary *resolved = resolveCanonicalTagForNote(
        tag, standardized, note, context
    );
    NSString *token = resolved[@"tokenContentIdentifier"];
    NSMutableArray<NSAttributedString *> *glyphs = [NSMutableArray array];
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        for (NSUInteger index = 0; index < count; index++) {
            id inlineAttachment = createInlineHashtagAttachment(
                note,
                resolved[@"displayText"],
                resolved[@"hashtag"],
                token,
                context
            );
            NSAttributedString *glyph = attachmentGlyphAttributedString(inlineAttachment);
            if (!inlineAttachment || !glyph.length) {
                failWithCode(@"fixture_failed", @"Could not create hashtag glyph");
            }
            [glyphs addObject:glyph];
        }
        appendHashtagGlyphsAtEnd(note, glyphs);
        refreshNoteHashtags(note);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(note, @"notesctl duplicate hashtag test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not create duplicate hashtag fixture", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": tag,
        @"count": @(count),
    });
}

static void legacyHashtagTokenFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSString *tag = tagDisplayTextFromRequest(command[@"tag"]);
    NSString *standardized = tag.length
        ? smartFolderStandardizedTag(tag)
        : nil;
    NSString *altText = [NSString stringWithFormat:@"#%@", tag];
    if (!tag.length || !standardized.length ||
        !isExactLegacyASCIIHashtag(altText, tag, standardized)) {
        failWithCode(@"invalid_request", @"tag is required");
    }
    NSString *error = nil;
    NSDictionary *inventory = activeHashtagGlyphInventory(note, &error);
    NSArray<NSString *> *keys = inventory[@"keys"];
    NSArray *attachments = inventory[@"inlineAttachments"];
    if (!inventory || keys.count != attachments.count) {
        failWithCode(
            @"fixture_failed", error ?: @"Could not inspect hashtag fixtures"
        );
    }
    NSUInteger changed = 0;
    @try {
        for (NSUInteger index = 0; index < keys.count; index++) {
            if (![keys[index] isEqualToString:standardized]) {
                continue;
            }
            id inlineAttachment = attachments[index];
            if (![ttObjectStringProperty(
                    inlineAttachment, @"tokenContentIdentifier")
                    isEqualToString:tag]) {
                [inlineAttachment setValue:tag
                                    forKey:@"tokenContentIdentifier"];
                bumpCloudChangeCount(
                    inlineAttachment,
                    @"notesctl legacy hashtag token test fixture"
                );
                changed += 1;
            }
        }
        if (!changed) {
            failWithCode(
                @"fixture_failed", @"No canonical hashtag token was changed"
            );
        }
        bumpCloudChangeCount(note, @"notesctl legacy hashtag token test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not create legacy hashtag token fixture", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": tag,
        @"changed": @(changed),
    });
}

static void setHashtagMetadataFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSString *tag = tagDisplayTextFromRequest(command[@"tag"]);
    NSString *standardized = tag.length
        ? smartFolderStandardizedTag(tag)
        : nil;
    NSString *token = [command[@"token"] isKindOfClass:[NSString class]]
        ? command[@"token"]
        : nil;
    NSString *altText = [command[@"altText"] isKindOfClass:[NSString class]]
        ? command[@"altText"]
        : nil;
    if (!standardized.length || (!token && !altText)) {
        failWithCode(
            @"invalid_request", @"tag and token or altText are required"
        );
    }
    NSString *error = nil;
    NSDictionary *inventory = activeHashtagGlyphInventory(note, &error);
    NSArray<NSString *> *keys = inventory[@"keys"];
    NSArray *attachments = inventory[@"inlineAttachments"];
    if (!inventory || keys.count != attachments.count) {
        failWithCode(
            @"fixture_failed", error ?: @"Could not inspect hashtag fixtures"
        );
    }
    NSUInteger changed = 0;
    @try {
        for (NSUInteger index = 0; index < keys.count; index++) {
            if (![keys[index] isEqualToString:standardized]) {
                continue;
            }
            id inlineAttachment = attachments[index];
            if (token && ![ttObjectStringProperty(
                    inlineAttachment, @"tokenContentIdentifier")
                    isEqualToString:token]) {
                [inlineAttachment setValue:token
                                    forKey:@"tokenContentIdentifier"];
                changed += 1;
            }
            if (altText && ![ttObjectStringProperty(
                    inlineAttachment, @"altText") isEqualToString:altText]) {
                [inlineAttachment setValue:altText forKey:@"altText"];
                changed += 1;
            }
            if (changed) {
                bumpCloudChangeCount(
                    inlineAttachment,
                    @"notesctl hashtag metadata test fixture"
                );
            }
            break;
        }
        if (!changed) {
            failWithCode(
                @"fixture_failed", @"No hashtag metadata was changed"
            );
        }
        bumpCloudChangeCount(note, @"notesctl hashtag metadata test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not mutate hashtag metadata fixture", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": tag,
        @"changed": @(changed),
    });
}

static NSDictionary *fixtureHashtagEntry(
    NSDictionary *command,
    id note
) {
    NSString *tag = tagDisplayTextFromRequest(command[@"tag"]);
    NSString *standardized = tag.length
        ? smartFolderStandardizedTag(tag)
        : nil;
    NSString *error = nil;
    NSDictionary *inventory = activeHashtagGlyphInventory(note, &error);
    NSArray<NSString *> *keys = inventory[@"keys"];
    NSUInteger index = standardized.length
        ? [keys indexOfObject:standardized]
        : NSNotFound;
    if (!inventory || index == NSNotFound ||
        index >= [inventory[@"ranges"] count] ||
        index >= [inventory[@"inlineAttachments"] count] ||
        index >= [inventory[@"displays"] count]) {
        failWithCode(
            @"fixture_failed",
            error ?: @"Fixture hashtag is unavailable"
        );
    }
    return @{
        @"tag": tag,
        @"standardized": standardized,
        @"range": inventory[@"ranges"][index],
        @"inlineAttachment": inventory[@"inlineAttachments"][index],
        @"display": inventory[@"displays"][index],
    };
}

static void styleHashtagFollowingSpaceFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSDictionary *entry = fixtureHashtagEntry(command, note);
    id mergeable = noteMergeableString(note);
    NSMutableAttributedString *content =
        mergeableAttributedStringContent(mergeable);
    NSUInteger spaceIndex = NSMaxRange([entry[@"range"] rangeValue]);
    if (!content || spaceIndex >= content.length ||
        [content.string characterAtIndex:spaceIndex] != ' ' ||
        !NCResponds(
            mergeable,
            @selector(replaceCharactersInRange:withAttributedString:))) {
        failWithCode(
            @"fixture_failed",
            @"Fixture hashtag has no following space"
        );
    }
    id style = newParagraphStyle(kTTStyleBody, nil);
    if (!style) {
        failWithCode(@"fixture_failed", @"Could not build fixture style");
    }
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        NSAttributedString *styledSpace = [[NSAttributedString alloc]
            initWithString:@" "
            attributes:@{ kTTStyleAttribute: style }];
        NCInstanceVoidReplaceRange(
            mergeable,
            @selector(replaceCharactersInRange:withAttributedString:),
            NSMakeRange(spaceIndex, 1),
            styledSpace
        );
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(note, @"notesctl hashtag space test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not style fixture hashtag space", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": entry[@"tag"],
    });
}

static void duplicateHashtagBackingIdentifierFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSDictionary *entry = fixtureHashtagEntry(command, note);
    NSString *standardized = entry[@"standardized"];
    NSDictionary *resolved = resolveCanonicalTagForNote(
        entry[@"display"], standardized, note, context
    );
    id original = entry[@"inlineAttachment"];
    NSString *duplicateIdentifier = ttObjectStringProperty(
        original, @"identifier"
    );
    id duplicate = createInlineHashtagAttachment(
        note,
        entry[@"display"],
        resolved[@"hashtag"],
        resolved[@"tokenContentIdentifier"],
        context
    );
    @try {
        NCInstanceVoid0(note, @selector(beginEditing));
        [duplicate setValue:duplicateIdentifier forKey:@"identifier"];
        NSAttributedString *duplicateGlyph =
            attachmentGlyphAttributedString(duplicate);
        if (!duplicateGlyph.length) {
            failWithCode(
                @"fixture_failed",
                @"Could not build duplicate hashtag glyph"
            );
        }
        appendHashtagGlyphsAtEnd(note, @[duplicateGlyph]);
        refreshNoteHashtags(note);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        bumpCloudChangeCount(
            duplicate,
            @"notesctl duplicate hashtag backing test fixture"
        );
        bumpCloudChangeCount(note, @"notesctl duplicate hashtag backing test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not duplicate hashtag backing identifier", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": entry[@"tag"],
        @"backingIdentifier": duplicateIdentifier,
    });
}

// Create an account with its default folders. Type 1 is iCloud, the kind
// nearly every library uses; type 3 is a local account. Nothing syncs: no
// CloudKit daemon ever sees a test store.
static id seedAccount(NSManagedObjectContext *context, int accountType, NSString *name) {
    Class accountClass = NCClass(@"ICAccount");
    SEL factory = NSSelectorFromString(@"newAccountWithIdentifier:type:context:");
    id account = NCClassResponds(accountClass, factory)
        ? ((id (*)(id, SEL, id, int, id))objc_msgSend)(
            accountClass, factory, [[NSUUID UUID] UUIDString], accountType, context)
        : nil;
    if (!account || !NCInstance0(account, NSSelectorFromString(@"defaultFolder"))) {
        failWithCode(@"fixture_failed", @"NotesShared did not create an account with a default folder");
    }
    [account setValue:name forKey:@"name"];
    return account;
}

// Give a brand-new store the one account every regression writes to, so the
// suite runs without reading anyone's Notes library.
static void seedStoreFixture(NSManagedObjectContext *context) {
    id account = nil;
    @try {
        account = seedAccount(context, 1, @"NotesCTL Tests");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not seed the test store", exception);
    }
    output(@{
        @"status": @"seeded",
        @"accountIdentifier": objectIdentifier(account) ?: @"",
    });
}

static void crossAccountHashtagBackingFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    id context
) {
    NSDictionary *entry = fixtureHashtagEntry(command, note);
    id otherAccount = nil;
    id inlineAttachment = entry[@"inlineAttachment"];
    @try {
        otherAccount = seedAccount(context, 3, @"NotesCTL Tests Local");
        [inlineAttachment setValue:otherAccount forKey:@"account"];
        bumpCloudChangeCount(
            inlineAttachment,
            @"notesctl cross-account hashtag backing test fixture"
        );
        bumpCloudChangeCount(note, @"notesctl cross-account hashtag backing test fixture");
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not move hashtag backing to another account", exception);
    }
    output(@{
        @"status": @"updated",
        @"identifier": identifier,
        @"tag": entry[@"tag"],
        @"otherAccountIdentifier": objectIdentifier(otherAccount) ?: @"",
    });
}

// Strip the paragraph UUID from one heading. Every NotesCTL writer mints the
// UUID up front; a heading typed in Notes.app has none until something links
// to it, and that is the state the section-link mint path needs.
static void clearParagraphUUIDFixture(
    NSDictionary *command,
    id note,
    NSManagedObjectContext *context
) {
    NSString *heading = [command[@"heading"] isKindOfClass:[NSString class]]
        ? command[@"heading"]
        : nil;
    @try {
        id mergeable = noteMergeableString(note);
        NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
        NSString *sectionName = @"";
        NSRange range = findSectionParagraphRange(content, heading, nil, &sectionName);
        if (range.location == NSNotFound) {
            failWithCode(@"fixture_failed", @"heading not found");
        }
        NSRange enclosing = [content.string paragraphRangeForRange:range];
        id bare = newParagraphStyle(
            paragraphStyleValue(paragraphOwnStyle(content, range)), nil);
        NCInstanceVoid1(bare, @selector(setUuid:), nil);
        NCInstanceVoid0(note, @selector(beginEditing));
        applyAttributesToMergeableString(mergeable, @{ kTTStyleAttribute: bare }, enclosing);
        if (NCResponds(note, @selector(didChangeNoteText))) {
            NCInstanceVoid0(note, @selector(didChangeNoteText));
        }
        NCInstanceVoid0(note, @selector(endEditing));
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not clear the paragraph UUID", exception);
    }

    NSManagedObjectContext *verify = buildManagedObjectContext(NULL, NULL);
    id verifiedNote = verify ? resolveNote(objectIdentifier(note), verify) : nil;
    NSMutableAttributedString *verified = verifiedNote
        ? mergeableAttributedStringContent(noteMergeableString(verifiedNote))
        : nil;
    NSString *verifiedName = @"";
    NSRange verifiedRange = verified
        ? findSectionParagraphRange(verified, heading, nil, &verifiedName)
        : NSMakeRange(NSNotFound, 0);
    NSUUID *leftover = verifiedRange.location == NSNotFound
        ? nil
        : paragraphStyleUUID(paragraphOwnStyle(verified, verifiedRange));
    if (verifiedRange.location == NSNotFound ||
        (leftover && [storedParagraphUUIDs(verifiedNote) containsObject:leftover])) {
        failWithCode(@"fixture_failed", @"heading still carries a paragraph UUID");
    }
    output(@{ @"status": @"updated", @"heading": verifiedName ?: @"" });
}

// An init called through objc_msgSend: it consumes the receiver and returns a
// retained object, which may be a different one (CloudKit's are).
typedef id (*FixtureInit1)(id __attribute__((ns_consumed)), SEL, id)
    __attribute__((ns_returns_retained));
typedef id (*FixtureInit2)(id __attribute__((ns_consumed)), SEL, id, id)
    __attribute__((ns_returns_retained));

// Share one note the way iCloud does: give it a CKShare anyone with the link
// can open. `folder` shares the note's folder instead, and `readOnly` makes
// this user a view-only participant. Nothing is uploaded; the share exists
// only in the test store.
static void shareNoteFixture(
    NSDictionary *command,
    NSString *identifier,
    id note,
    NSManagedObjectContext *context
) {
    BOOL readOnly = [command[@"readOnly"] boolValue];
    BOOL shareFolder = [command[@"folder"] boolValue];
    @try {
        id target = shareFolder ? NCInstance0(note, @selector(folder)) : note;
        id zone = ((FixtureInit2)objc_msgSend)(
            [NSClassFromString(@"CKRecordZoneID") alloc],
            NSSelectorFromString(@"initWithZoneName:ownerName:"),
            @"Notes", @"__defaultOwner__");
        id recordID = ((FixtureInit2)objc_msgSend)(
            [NSClassFromString(@"CKRecordID") alloc],
            NSSelectorFromString(@"initWithRecordName:zoneID:"),
            objectIdentifier(target), zone);
        id record = ((FixtureInit2)objc_msgSend)(
            [NSClassFromString(@"CKRecord") alloc],
            NSSelectorFromString(@"initWithRecordType:recordID:"),
            shareFolder ? @"Folder" : @"Note", recordID);
        id share = ((FixtureInit1)objc_msgSend)(
            [NSClassFromString(@"CKShare") alloc],
            NSSelectorFromString(@"initWithRootRecord:"), record);
        // CKShareParticipantPermission: 2 is read-only, 3 is read-write.
        ((void (*)(id, SEL, NSInteger))objc_msgSend)(
            share, NSSelectorFromString(@"setPublicPermission:"), 3);
        if (readOnly) {
            id me = NCInstance0(share, NSSelectorFromString(@"currentUserParticipant"));
            ((void (*)(id, SEL, NSInteger))objc_msgSend)(
                me, NSSelectorFromString(@"setPermission:"), 2);
        }
        NCInstanceVoid1(target, NSSelectorFromString(@"setServerShare:"), share);
        saveContext(context);
    } @catch (NSException *exception) {
        failException(@"Could not share the fixture note", exception);
    }

    NSManagedObjectContext *verify = buildManagedObjectContext(NULL, NULL);
    id verified = verify ? resolveNote(identifier, verify) : nil;
    BOOL shared = objectIsShared(verified);
    BOOL viewOnly = editBoolForSelector(verified, @selector(isSharedReadOnly));
    if (!shared || viewOnly != readOnly) {
        failWithCode(@"fixture_failed", @"NotesShared does not see the note as shared");
    }
    output(@{ @"status": @"updated", @"identifier": identifier, @"readOnly": @(viewOnly) });
}

// Who Notes says wrote each run of a note's text. `userRecordName` first gives
// the test account an iCloud user; `fillWriters` first adds that many made-up
// writers to the note's writer record.
static void noteAuthorsFixture(
    NSDictionary *command,
    id note,
    NSManagedObjectContext *context
) {
    NSMutableArray *runs = [NSMutableArray array];
    @try {
        NSString *userRecordName = command[@"userRecordName"];
        if ([userRecordName isKindOfClass:[NSString class]]) {
            [[note valueForKey:@"account"] setValue:userRecordName forKey:@"userRecordName"];
        }
        SEL addUser = NSSelectorFromString(@"addUserID:forReplicaID:");
        for (NSInteger i = [command[@"fillWriters"] integerValue]; i > 0; i--) {
            ((BOOL (*)(id, SEL, id, id))objc_msgSend)(note, addUser, @"someone-else", [NSUUID UUID]);
        }
        saveContext(context);

        id mergeable = NCInstance0(note, @selector(mergeableString));
        NSString *text = [(NSAttributedString *)NCInstance0(
            mergeable, @selector(attributedString)) string];
        SEL trustsSelector = NSSelectorFromString(@"trustsTimestampsFromReplicaID:");
        for (id edit in (NSArray *)NCInstance0(mergeable, NSSelectorFromString(@"edits"))) {
            id writer = NCInstance0(edit, NSSelectorFromString(@"replicaID"));
            NSRange range = ((NSRange (*)(id, SEL))objc_msgSend)(edit, @selector(range));
            BOOL trusted = ((BOOL (*)(id, SEL, id))objc_msgSend)(note, trustsSelector, writer);
            [runs addObject:@{
                @"text": [text substringWithRange:range],
                @"userID": NCInstance1(
                    note, NSSelectorFromString(@"userIDForReplicaID:"), writer) ?: @"",
                @"timestampsTrusted": @(trusted),
            }];
        }
    } @catch (NSException *exception) {
        failException(@"Could not read the fixture note's authors", exception);
    }
    output(@{
        @"status": @"read",
        @"runs": runs,
        @"needsPush": @(editBoolForSelector(note, @selector(needsToBePushedToCloud))),
    });
}

int main(int argc, const char *argv[]) {
    (void)argc;
    (void)argv;
    @autoreleasepool {
        NSDictionary *command = readFixtureCommand();
        NSString *action = [command[@"action"] isKindOfClass:[NSString class]]
            ? command[@"action"]
            : @"inline_chip";
        NSString *identifier = [command[@"identifier"] isKindOfClass:[NSString class]]
            ? command[@"identifier"]
            : nil;
        NSString *placeholder = [command[@"placeholder"] isKindOfClass:[NSString class]]
            ? command[@"placeholder"]
            : nil;
        BOOL seeding = [action isEqualToString:@"seed_store"];
        if (!seeding && !identifier.length) {
            failWithCode(@"invalid_request", @"identifier is required");
        }

        gValidatedPrivateStorePath = [requireExplicitPrivateCopyStore() copy];
        installCopyStoreRedirectsIfNeeded();
        requireContext();
        NSManagedObjectContext *context = sharedNoteContext();
        if (seeding) {
            seedStoreFixture(context);
            return 0;
        }
        id note = resolveNote(identifier, context);
        if (!note) {
            failWithCode(@"invalid_request", @"Fixture note not found");
        }
        if ([action isEqualToString:@"share_note"]) {
            shareNoteFixture(command, identifier, note, context);
            return 0;
        }
        if ([action isEqualToString:@"note_authors"]) {
            noteAuthorsFixture(command, note, context);
            return 0;
        }
        if ([action isEqualToString:@"clear_paragraph_uuid"]) {
            clearParagraphUUIDFixture(command, note, context);
            return 0;
        }
        if ([action isEqualToString:@"duplicate_hashtag"]) {
            duplicateHashtagFixture(command, identifier, note, context);
            return 0;
        }
        if ([action isEqualToString:@"legacy_hashtag_token"]) {
            legacyHashtagTokenFixture(command, identifier, note, context);
            return 0;
        }
        if ([action isEqualToString:@"set_hashtag_metadata"]) {
            setHashtagMetadataFixture(command, identifier, note, context);
            return 0;
        }
        if ([action isEqualToString:@"style_hashtag_following_space"]) {
            styleHashtagFollowingSpaceFixture(
                command, identifier, note, context
            );
            return 0;
        }
        if ([action isEqualToString:
                @"duplicate_hashtag_backing_identifier"]) {
            duplicateHashtagBackingIdentifierFixture(
                command, identifier, note, context
            );
            return 0;
        }
        if ([action isEqualToString:@"cross_account_hashtag_backing"]) {
            crossAccountHashtagBackingFixture(
                command, identifier, note, context
            );
            return 0;
        }
        if (![action isEqualToString:@"inline_chip"]) {
            failWithCode(@"invalid_request", @"Unknown fixture action");
        }
        if (!placeholder.length) {
            failWithCode(@"invalid_request", @"placeholder is required");
        }
        id mergeable = noteMergeableString(note);
        NSMutableAttributedString *content = mergeableAttributedStringContent(mergeable);
        if (!content.length ||
            !NCResponds(mergeable, @selector(replaceCharactersInRange:withAttributedString:))) {
            failWithCode(@"cloud_incomplete", @"Fixture note has no native attributed content");
        }

        __block NSRange target = NSMakeRange(NSNotFound, 0);
        __block NSUInteger matches = 0;
        NSString *text = content.string ?: @"";
        [text enumerateSubstringsInRange:NSMakeRange(0, text.length)
                                 options:NSStringEnumerationByParagraphs
                              usingBlock:^(NSString *substring,
                                           NSRange paragraphRange,
                                           __unused NSRange enclosingRange,
                                           __unused BOOL *stop) {
            if ([substring isEqualToString:placeholder]) {
                target = paragraphRange;
                matches += 1;
            }
        }];
        if (matches != 1 || target.location == NSNotFound) {
            failWithCode(@"selector_conflict", @"Fixture placeholder must match once");
        }

        NSString *inlineID = NSUUID.UUID.UUIDString.uppercaseString;
        NSString *token = [NSString stringWithFormat:
            @"applenotes://showNote?identifier=%@", identifier];
        id attachment = createInlineLinkAttachment(
            note, inlineID, @"Screenshots", token, context);
        NSMutableAttributedString *glyph =
            [attachmentGlyphAttributedString(attachment) mutableCopy];
        id subheading = newParagraphStyle(kTTStyleSubheading, nil);
        if (!attachment || !glyph.length || !subheading) {
            failWithCode(@"fixture_failed", @"Could not create native inline chip fixture");
        }
        [glyph addAttribute:kTTStyleAttribute
                      value:subheading
                      range:NSMakeRange(0, glyph.length)];

        @try {
            NCInstanceVoid0(note, @selector(beginEditing));
            NCInstanceVoidReplaceRange(
                mergeable,
                @selector(replaceCharactersInRange:withAttributedString:),
                target,
                glyph
            );
            if (NCResponds(note, @selector(didChangeNoteText))) {
                NCInstanceVoid0(note, @selector(didChangeNoteText));
            }
            NCInstanceVoid0(note, @selector(endEditing));
            editRegenerateNote(note);
            stampNoteDates(note, NO);
            bumpCloudChangeCount(note, @"notesctl native test fixture");
            saveContext(context);
        } @catch (NSException *exception) {
            failException(@"Could not write native inline chip fixture", exception);
        }

        NSString *verifyPath = nil;
        NSString *verifyError = nil;
        NSManagedObjectContext *verify = buildManagedObjectContext(&verifyPath, &verifyError);
        id verifiedNote = verify ? resolveNote(identifier, verify) : nil;
        NSMutableAttributedString *verifiedContent = verifiedNote
            ? mergeableAttributedStringContent(noteMergeableString(verifiedNote))
            : nil;
        if (!verifiedContent || editGlyphCount(verifiedContent, inlineID, kLinkInlineUTI) != 1) {
            failWithCode(
                @"verification_failed",
                verifyError ?: @"Native inline chip fixture did not persist exactly once"
            );
        }
        __block BOOL isSubheading = NO;
        [verifiedContent enumerateAttribute:@"NSAttachment"
                                    inRange:NSMakeRange(0, verifiedContent.length)
                                    options:0
                                 usingBlock:^(id value, NSRange range, BOOL *stop) {
            if ([attachmentIdentifierFromTTAttachment(value) isEqualToString:inlineID]) {
                id style = [verifiedContent attribute:kTTStyleAttribute
                                              atIndex:range.location
                                       effectiveRange:NULL];
                isSubheading = paragraphStyleValue(style) == kTTStyleSubheading;
                *stop = YES;
            }
        }];
        if (!isSubheading) {
            failWithCode(
                @"verification_failed",
                @"Native inline chip fixture did not preserve subheading style"
            );
        }
        output(@{
            @"status": @"updated",
            @"identifier": identifier,
            @"attachmentIdentifier": inlineID,
        });
    }
    return 0;
}
