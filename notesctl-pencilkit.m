// notesctl-pencilkit: PencilKit bridge for decoding Apple Notes drawings.
//
// Usage:
//   decode <infile> <outjson>   Parse a PKDrawing blob (ZMERGEABLEDATA1 of a
//                               com.apple.drawing.2 attachment) into stroke JSON.
//
// Stroke JSON schema:
//   { "strokes": [ { "inkType": "com.apple.ink.pen",
//                    "color": {"red":0-255,"green":0-255,"blue":0-255,"alpha":0-1},
//                    "width": <float>,
//                    "points": [ {"x":<f>,"y":<f>}, ... ] }, ... ] }
//
// Build:
//   NATIVE_ARCH=$(uname -m)
//   COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"
//   clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O \
//       -framework Foundation -framework AppKit \
//       -framework PencilKit -o notesctl-pencilkit notesctl-pencilkit.m

#import <Foundation/Foundation.h>
#import <PencilKit/PencilKit.h>
#import <AppKit/AppKit.h>

static int DecodeDrawing(NSString *inPath, NSString *outPath) {
    NSData *data = [NSData dataWithContentsOfFile:inPath];
    if (!data) { fprintf(stderr, "cannot read %s\n", inPath.UTF8String); return 2; }
    NSError *err = nil;
    PKDrawing *drawing = [[PKDrawing alloc] initWithData:data error:&err];
    if (!drawing) {
        fprintf(stderr, "PKDrawing initWithData failed: %s\n",
                err ? err.localizedDescription.UTF8String : "nil");
        return 1;
    }
    NSMutableArray *strokesOut = [NSMutableArray array];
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
        CGFloat sumW = 0; NSUInteger count = path.count;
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
            @"color": @{ @"red": @((int)round(c.redComponent*255)),
                         @"green": @((int)round(c.greenComponent*255)),
                         @"blue": @((int)round(c.blueComponent*255)),
                         @"alpha": @(c.alphaComponent) },
            @"width": @(count ? sumW / count : 1.0),
            @"pointCount": @(count),
            @"points": pts,
        }];
    }
    NSDictionary *out = @{ @"strokeCount": @(drawing.strokes.count), @"strokes": strokesOut };
    NSData *json = [NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
    if (![json writeToFile:outPath atomically:YES]) {
        fprintf(stderr, "cannot write %s\n", outPath.UTF8String); return 2;
    }
    return 0;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc < 4) {
            fprintf(stderr, "usage: notesctl-pencilkit decode <in> <out>\n");
            return 2;
        }
        NSString *mode = [NSString stringWithUTF8String:argv[1]];
        NSString *in = [NSString stringWithUTF8String:argv[2]];
        NSString *out = [NSString stringWithUTF8String:argv[3]];
        if ([mode isEqualToString:@"decode"]) return DecodeDrawing(in, out);
        fprintf(stderr, "unknown mode %s\n", mode.UTF8String);
        return 2;
    }
}
