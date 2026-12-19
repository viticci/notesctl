// notesctl-paper: Paper bundle helper for decoding Apple Notes com.apple.paper drawings.
//
// Modes:
//   decode <bundle-path> <outjson>   Scan bundle Database/data.sqlite3 Reference rows for
//                                    PKDrawing blobs; emit stroke JSON when found.
//
// Build:
//   NATIVE_ARCH=$(uname -m)
//   COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"
//   clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O \
//       -framework Foundation -framework AppKit -framework PencilKit \
//       -framework PaperKit -sectcreate __TEXT __info_plist notesctl-pencilkit-Info.plist \
//       -lsqlite3 -o notesctl-paper notesctl-paper.m

#import <Foundation/Foundation.h>
#import <PencilKit/PencilKit.h>
#import <AppKit/AppKit.h>
#import <sqlite3.h>

#define NOTESCTL_MAX_REFERENCE_BYTES (16 * 1024 * 1024)
#define NOTESCTL_MAX_REFERENCE_TOTAL_BYTES (32 * 1024 * 1024)
#define NOTESCTL_MAX_STROKES 4096
#define NOTESCTL_MAX_REFERENCES_PER_STROKE 4
#define NOTESCTL_MAX_METADATA_REFERENCE_ROWS 3
#define NOTESCTL_MAX_REFERENCE_ROWS \
    ((NOTESCTL_MAX_STROKES * NOTESCTL_MAX_REFERENCES_PER_STROKE) + \
     NOTESCTL_MAX_METADATA_REFERENCE_ROWS)
#define NOTESCTL_MAX_POINTS 250000

static NSDictionary *StrokeJSONFromDrawing(PKDrawing *drawing) {
    NSMutableArray *strokesOut = [NSMutableArray array];
    NSUInteger totalPoints = 0;
    for (PKStroke *stroke in drawing.strokes) {
        PKInk *ink = stroke.ink;
        NSColor *c = [ink.color colorUsingColorSpace:[NSColorSpace sRGBColorSpace]];
        PKStrokePath *path = stroke.path;
        // Path locations are local to the stroke; its transform places them in
        // the drawing and scales the rendered width.
        CGAffineTransform transform = stroke.transform;
        CGFloat widthScale = sqrt(fabs(transform.a * transform.d - transform.b * transform.c));
        // Synced drawing data can carry NaN or infinite values, and
        // NSJSONSerialization aborts on them. Drop such a stroke, as the
        // PaperKit decoder does, instead of losing the whole drawing.
        BOOL finite = isfinite(widthScale) && isfinite(c.redComponent) &&
            isfinite(c.greenComponent) && isfinite(c.blueComponent) &&
            isfinite(c.alphaComponent);
        NSMutableArray *pts = [NSMutableArray array];
        CGFloat sumW = 0;
        NSUInteger count = path.count;
        if (strokesOut.count >= NOTESCTL_MAX_STROKES ||
            count > NOTESCTL_MAX_POINTS - totalPoints) {
            return nil;
        }
        totalPoints += count;
        for (NSUInteger i = 0; finite && i < count; i++) {
            PKStrokePoint *p = [path pointAtIndex:i];
            CGPoint location = CGPointApplyAffineTransform(p.location, transform);
            CGFloat pointWidth = p.size.width * widthScale;
            sumW += pointWidth;
            finite = isfinite(location.x) && isfinite(location.y) &&
                isfinite(pointWidth) && isfinite(p.opacity) && isfinite(p.force) &&
                isfinite(sumW);
            [pts addObject:@{ @"x": @(location.x), @"y": @(location.y),
                              @"width": @(pointWidth), @"opacity": @(p.opacity),
                              @"force": @(p.force) }];
        }
        if (!finite) {
            continue;
        }
        [strokesOut addObject:@{
            @"inkType": ink.inkType ?: @"",
            @"color": @{ @"red": @((int)round(c.redComponent * 255)),
                         @"green": @((int)round(c.greenComponent * 255)),
                         @"blue": @((int)round(c.blueComponent * 255)),
                         @"alpha": @(c.alphaComponent) },
            @"width": @(count ? sumW / count : 1.0),
            @"pointCount": @(count),
            @"points": pts,
        }];
    }
    return @{ @"strokeCount": @(drawing.strokes.count),
              @"strokes": strokesOut,
              @"vectorDecode": drawing.strokes.count ? @"strokes-only" : @"raster-fallback",
              @"decodePath": @"legacy-pkdrawing-reference",
              @"bestEffort": @YES };
}

static NSDictionary *BundleMeta(NSString *bundlePath) {
    NSString *dbPath = [bundlePath stringByAppendingPathComponent:@"Database/data.sqlite3"];
    NSMutableDictionary *meta = [@{
        @"bundlePath": bundlePath ?: @"",
        @"databasePath": dbPath ?: @"",
        @"databaseExists": @([[NSFileManager defaultManager] fileExistsAtPath:dbPath]),
        @"referenceCount": @0,
        @"crdtReferenceCount": @0,
        @"largestReferenceBytes": @0,
    } mutableCopy];

    sqlite3 *db = NULL;
    if (sqlite3_open_v2(dbPath.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        return meta;
    }

    sqlite3_stmt *stmt = NULL;
    const char *sql = "SELECT length(Data), substr(Data, 1, 4) FROM Reference LIMIT ?";
    if (sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) == SQLITE_OK) {
        sqlite3_bind_int(stmt, 1, NOTESCTL_MAX_REFERENCE_ROWS);
        NSUInteger refs = 0, crdt = 0, largest = 0;
        while (sqlite3_step(stmt) == SQLITE_ROW) {
            refs++;
            sqlite3_int64 dataLength = sqlite3_column_int64(stmt, 0);
            if (dataLength > (sqlite3_int64)largest) largest = (NSUInteger)dataLength;
            const void *bytes = sqlite3_column_blob(stmt, 1);
            int prefixLength = sqlite3_column_bytes(stmt, 1);
            if (bytes && prefixLength >= 4) {
                if (memcmp(bytes, "crdt", 4) == 0) crdt++;
            }
        }
        meta[@"referenceCount"] = @(refs);
        meta[@"crdtReferenceCount"] = @(crdt);
        meta[@"largestReferenceBytes"] = @(largest);
        sqlite3_finalize(stmt);
    }
    sqlite3_close(db);
    return meta;
}

static int DecodeBundle(NSString *bundlePath, NSString *outPath) {
    NSString *dbPath = [bundlePath stringByAppendingPathComponent:@"Database/data.sqlite3"];
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(dbPath.UTF8String, &db, SQLITE_OPEN_READONLY, NULL) != SQLITE_OK) {
        fprintf(stderr, "cannot open %s\n", dbPath.UTF8String);
        return 2;
    }

    PKDrawing *recoveredDrawing = nil;
    sqlite3_stmt *stmt = NULL;
    const char *sql = "SELECT Data FROM Reference WHERE length(Data) <= ? ORDER BY length(Data) DESC LIMIT ?";
    if (sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) == SQLITE_OK) {
        sqlite3_bind_int64(stmt, 1, NOTESCTL_MAX_REFERENCE_BYTES);
        sqlite3_bind_int(stmt, 2, NOTESCTL_MAX_REFERENCE_ROWS);
        NSUInteger totalReferenceBytes = 0;
        while (sqlite3_step(stmt) == SQLITE_ROW) {
            const void *bytes = sqlite3_column_blob(stmt, 0);
            int len = sqlite3_column_bytes(stmt, 0);
            if (!bytes || len <= 0) continue;
            if ((NSUInteger)len > NOTESCTL_MAX_REFERENCE_TOTAL_BYTES - totalReferenceBytes) {
                break;
            }
            totalReferenceBytes += (NSUInteger)len;
            NSData *blob = [NSData dataWithBytes:bytes length:len];
            NSError *err = nil;
            PKDrawing *drawing = [[PKDrawing alloc] initWithData:blob error:&err];
            if (drawing && drawing.strokes.count > 0) {
                recoveredDrawing = drawing;
                break;
            }
        }
        sqlite3_finalize(stmt);
    }
    sqlite3_close(db);

    NSDictionary *out = nil;
    if (recoveredDrawing) {
        out = StrokeJSONFromDrawing(recoveredDrawing);
        if (!out) {
            fprintf(stderr, "decoded drawing exceeds stroke or point limits\n");
            return 2;
        }
    } else {
        out = @{ @"strokeCount": @0,
                 @"strokes": @[],
                 @"vectorDecode": @"raster-fallback",
                 @"decodePath": @"legacy-pkdrawing-reference",
                 @"bestEffort": @YES,
                 @"bundle": BundleMeta(bundlePath) };
    }

    NSData *json = [NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
    if (![json writeToFile:outPath atomically:YES]) {
        fprintf(stderr, "cannot write %s\n", outPath.UTF8String);
        return 2;
    }
    return 0;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc < 4) {
            fprintf(stderr, "usage: notesctl-paper decode <bundle-path> <outjson>\n");
            return 2;
        }
        NSString *mode = [NSString stringWithUTF8String:argv[1]];
        NSString *bundlePath = [NSString stringWithUTF8String:argv[2]];
        NSString *outPath = [NSString stringWithUTF8String:argv[3]];
        if ([mode isEqualToString:@"decode"]) return DecodeBundle(bundlePath, outPath);
        fprintf(stderr, "unknown mode %s\n", mode.UTF8String);
        return 2;
    }
}
