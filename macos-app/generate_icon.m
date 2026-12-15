#import <Cocoa/Cocoa.h>
#import <CoreGraphics/CoreGraphics.h>
#include <arpa/inet.h>

static NSData *renderIconPNGData(int size) {
    CGFloat s = (CGFloat)size;
    NSBitmapImageRep *rep = [[NSBitmapImageRep alloc]
        initWithBitmapDataPlanes:NULL
                      pixelsWide:size
                      pixelsHigh:size
                   bitsPerSample:8
                 samplesPerPixel:4
                        hasAlpha:YES
                        isPlanar:NO
                  colorSpaceName:NSDeviceRGBColorSpace
                     bytesPerRow:0
                    bitsPerPixel:0];

    [NSGraphicsContext saveGraphicsState];
    NSGraphicsContext *nsCtx = [NSGraphicsContext graphicsContextWithBitmapImageRep:rep];
    [NSGraphicsContext setCurrentContext:nsCtx];
    CGContextRef ctx = [nsCtx CGContext];

    CGContextClearRect(ctx, CGRectMake(0, 0, s, s));

    CGFloat pad = s * 0.098;
    CGRect box = CGRectMake(pad, pad, s - pad * 2.0, s - pad * 2.0);
    CGFloat radius = box.size.width * 0.225;

    CGPathRef bgPath = CGPathCreateWithRoundedRect(box, radius, radius, NULL);
    CGContextSaveGState(ctx);
    CGContextAddPath(ctx, bgPath);
    CGContextClip(ctx);

    CGColorSpaceRef cs = CGColorSpaceCreateDeviceRGB();
    CGFloat comps[] = {
        0x20 / 255.0, 0x21 / 255.0, 0x24 / 255.0, 1.0,
        0x13 / 255.0, 0x13 / 255.0, 0x15 / 255.0, 1.0
    };
    CGFloat locs[] = {0.0, 1.0};
    CGGradientRef grad = CGGradientCreateWithColorComponents(cs, comps, locs, 2);
    CGContextDrawLinearGradient(ctx, grad, CGPointMake(s * 0.5, CGRectGetMaxY(box)), CGPointMake(s * 0.5, CGRectGetMinY(box)), 0);
    CGGradientRelease(grad);
    CGContextRestoreGState(ctx);

    CGContextAddPath(ctx, bgPath);
    CGContextSetRGBStrokeColor(ctx, 1.0, 1.0, 1.0, 0.14);
    CGContextSetLineWidth(ctx, MAX(1.0, s * 0.008));
    CGContextStrokePath(ctx);
    CGPathRelease(bgPath);

    CGFloat trackW = box.size.width * 0.165;
    CGFloat trackH = box.size.height * 0.46;
    CGFloat gap = box.size.width * 0.13;
    CGFloat centerY = s * 0.5;
    CGFloat pRad = trackW * 0.24;

    CGRect leftRect = CGRectMake(s * 0.5 - gap * 0.5 - trackW, centerY - trackH * 0.5, trackW, trackH);
    CGPathRef leftP = CGPathCreateWithRoundedRect(leftRect, pRad, pRad, NULL);
    CGContextAddPath(ctx, leftP);
    CGContextSetRGBFillColor(ctx, 0xED / 255.0, 0xED / 255.0, 0xED / 255.0, 1.0);
    CGContextFillPath(ctx);
    CGPathRelease(leftP);

    CGFloat clipGap = s * 0.036;
    CGFloat clipH = (trackH - clipGap) * 0.5;
    CGFloat rightX = s * 0.5 + gap * 0.5;
    CGRect rightTop = CGRectMake(rightX, centerY + clipGap * 0.5, trackW, clipH);
    CGRect rightBot = CGRectMake(rightX, centerY - trackH * 0.5, trackW, clipH);

    CGPathRef rtP = CGPathCreateWithRoundedRect(rightTop, pRad, pRad, NULL);
    CGContextAddPath(ctx, rtP);
    CGContextSetRGBFillColor(ctx, 0xED / 255.0, 0xED / 255.0, 0xED / 255.0, 1.0);
    CGContextFillPath(ctx);
    CGPathRelease(rtP);

    CGPathRef rbP = CGPathCreateWithRoundedRect(rightBot, pRad, pRad, NULL);
    CGContextAddPath(ctx, rbP);
    CGContextSetRGBFillColor(ctx, 0xED / 255.0, 0xED / 255.0, 0xED / 255.0, 0.42);
    CGContextFillPath(ctx);
    CGPathRelease(rbP);

    CGFloat bridgeH = s * 0.056;
    CGFloat bridgeW = gap + trackW * 0.76;
    CGRect bridgeRect = CGRectMake(s * 0.5 - bridgeW * 0.5, centerY - bridgeH * 0.5, bridgeW, bridgeH);
    CGPathRef brP = CGPathCreateWithRoundedRect(bridgeRect, bridgeH * 0.5, bridgeH * 0.5, NULL);
    CGContextAddPath(ctx, brP);
    CGContextSetRGBFillColor(ctx, 0x0A / 255.0, 0x84 / 255.0, 0xFF / 255.0, 1.0);
    CGContextFillPath(ctx);
    CGPathRelease(brP);

    CGColorSpaceRelease(cs);
    [NSGraphicsContext restoreGraphicsState];

    return [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}];
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2) return 1;
        NSString *icnsOut = [NSString stringWithUTF8String:argv[1]];
        struct { const char *ostype; int px; } chunks[] = {
            {"icp4", 16}, {"icp5", 32}, {"icp6", 64},
            {"ic07", 128}, {"ic08", 256}, {"ic09", 512}, {"ic10", 1024},
            {"ic11", 32}, {"ic12", 64}, {"ic13", 256}, {"ic14", 512}
        };
        NSMutableData *body = [NSMutableData data];
        for (int i = 0; i < 11; i++) {
            NSData *png = renderIconPNGData(chunks[i].px);
            uint32_t chunkLen = htonl((uint32_t)(8 + png.length));
            [body appendBytes:chunks[i].ostype length:4];
            [body appendBytes:&chunkLen length:4];
            [body appendData:png];
        }
        NSMutableData *icns = [NSMutableData dataWithCapacity:8 + body.length];
        uint32_t totalLen = htonl((uint32_t)(8 + body.length));
        [icns appendBytes:"icns" length:4];
        [icns appendBytes:&totalLen length:4];
        [icns appendData:body];
        [icns writeToFile:icnsOut atomically:YES];
    }
    return 0;
}
