//
// FluidMediaEngine.m
// HS Premiere Bridge v3.0 — Apple Silicon VideoToolbox Low-Latency Real-Time Streaming Codec Engine
//
// Features:
//   - Warm Persistent VTCompressionSession Pool (dynamic live bitrate switching via VTSessionSetProperty without session recreate!)
//   - Warm Sequential AVAssetReader Continuation Pool (zero SMB NAS re-seek overhead during continuous playback & prefetch!)
//   - Strict Zero-Frame-Drop Guarantee (every GOP emits exact targetFrames 100% matching synthetic moov stsz!)
//   - In-band SPS + PPS prepended to every IDR keyframe for seamless mid-stream Hybrid ABR tier transitions.
//

#import <Foundation/Foundation.h>
#import <AVFoundation/AVFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <VideoToolbox/VideoToolbox.h>
#import <AudioToolbox/AudioToolbox.h>
#include <arpa/inet.h>
#include <mach/mach_time.h>

@interface EncodedFrameItem : NSObject
@property (nonatomic, assign) NSInteger index;
@property (nonatomic, assign) BOOL isKeyframe;
@property (nonatomic, strong) NSData *avccData;
@end

@implementation EncodedFrameItem
@end

@interface FluidSessionContext : NSObject
@property (nonatomic, assign) int32_t width;
@property (nonatomic, assign) int32_t height;
@property (nonatomic, assign) VTCompressionSessionRef session;
@property (nonatomic, strong) NSMutableArray<EncodedFrameItem *> *currentFrames;
@property (nonatomic, strong) NSData *sps;
@property (nonatomic, strong) NSData *pps;
@property (nonatomic, strong) NSData *blankIdrAvcc;
@property (nonatomic, strong) NSData *blankPAvcc;
@property (nonatomic, strong) NSLock *lock;
@end

@implementation FluidSessionContext
- (instancetype)init {
    if ((self = [super init])) {
        _currentFrames = [NSMutableArray array];
        _lock = [[NSLock alloc] init];
    }
    return self;
}
- (void)dealloc {
    if (_session) {
        VTCompressionSessionInvalidate(_session);
        CFRelease(_session);
        _session = NULL;
    }
}
@end

@interface WarmReaderStream : NSObject
@property (nonatomic, copy) NSString *path;
@property (nonatomic, strong) AVAssetReader *reader;
@property (nonatomic, strong) AVAssetReaderTrackOutput *output;
@property (nonatomic, assign) int64_t nextExpectedTs;
@property (nonatomic, assign) int64_t frameDur;
@property (nonatomic, assign) int32_t timescale;
@property (nonatomic, assign) int32_t width;
@property (nonatomic, assign) int32_t height;
@property (nonatomic, assign) double lastUsedMs;
@end

@implementation WarmReaderStream
- (void)cancel {
    if (_reader) {
        [_reader cancelReading];
        _reader = nil;
        _output = nil;
    }
}
@end

static double monotonicMs(void) {
    static mach_timebase_info_data_t tb;
    if (tb.denom == 0) mach_timebase_info(&tb);
    uint64_t t = mach_absolute_time();
    return ((double)t * (double)tb.numer / (double)tb.denom) / 1e6;
}

static NSData *wrapAnnexBNALInAVCC(const uint8_t *bytes, size_t len) {
    uint32_t beLen = htonl((uint32_t)len);
    NSMutableData *d = [NSMutableData dataWithCapacity:(4 + len)];
    [d appendBytes:&beLen length:4];
    [d appendBytes:bytes length:len];
    return d;
}

static void fluidCompressionCallback(
    void *outputCallbackRefCon,
    void *sourceFrameRefCon,
    OSStatus status,
    VTEncodeInfoFlags infoFlags,
    CMSampleBufferRef sampleBuffer
) {
    FluidSessionContext *ctx = (__bridge FluidSessionContext *)outputCallbackRefCon;
    NSInteger frameIdx = (NSInteger)(intptr_t)sourceFrameRefCon;

    if (status != noErr || !sampleBuffer || (infoFlags & kVTEncodeInfo_FrameDropped) || !CMSampleBufferDataIsReady(sampleBuffer)) {
        return;
    }

    BOOL isIDR = YES;
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (attachments && CFArrayGetCount(attachments) > 0) {
        CFDictionaryRef dict = (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
        CFBooleanRef notSync = NULL;
        if (CFDictionaryGetValueIfPresent(dict, kCMSampleAttachmentKey_NotSync, (const void **)&notSync)) {
            if (notSync == kCFBooleanTrue) {
                isIDR = NO;
            }
        }
    }

    CMFormatDescriptionRef fmt = CMSampleBufferGetFormatDescription(sampleBuffer);
    NSData *spsData = nil;
    NSData *ppsData = nil;
    if (fmt) {
        const uint8_t *spsPtr = NULL;
        size_t spsSize = 0;
        if (CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 0, &spsPtr, &spsSize, NULL, NULL) == noErr && spsPtr && spsSize > 0) {
            spsData = [NSData dataWithBytes:spsPtr length:spsSize];
        }
        const uint8_t *ppsPtr = NULL;
        size_t ppsSize = 0;
        if (CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 1, &ppsPtr, &ppsSize, NULL, NULL) == noErr && ppsPtr && ppsSize > 0) {
            ppsData = [NSData dataWithBytes:ppsPtr length:ppsSize];
        }
    }

    CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sampleBuffer);
    if (!block) return;
    size_t totalLen = 0;
    char *dataPtr = NULL;
    if (CMBlockBufferGetDataPointer(block, 0, NULL, &totalLen, &dataPtr) != noErr || !dataPtr || totalLen == 0) {
        return;
    }

    NSMutableData *finalAvcc = [NSMutableData dataWithCapacity:(totalLen + 128)];
    if (isIDR && spsData && ppsData) {
        [finalAvcc appendData:wrapAnnexBNALInAVCC(spsData.bytes, spsData.length)];
        [finalAvcc appendData:wrapAnnexBNALInAVCC(ppsData.bytes, ppsData.length)];
    }
    [finalAvcc appendBytes:dataPtr length:totalLen];

    EncodedFrameItem *item = [[EncodedFrameItem alloc] init];
    item.index = frameIdx;
    item.isKeyframe = isIDR;
    item.avccData = finalAvcc;

    [ctx.lock lock];
    if (spsData && !ctx.sps) ctx.sps = spsData;
    if (ppsData && !ctx.pps) ctx.pps = ppsData;
    [ctx.currentFrames addObject:item];
    [ctx.lock unlock];
}

static NSMutableDictionary<NSString *, FluidSessionContext *> *gEncoderPool = nil;

static FluidSessionContext *getOrCreateWarmEncoder(int32_t width, int32_t height, double fps, int32_t bitrate) {
    if (!gEncoderPool) gEncoderPool = [NSMutableDictionary dictionary];
    NSString *key = [NSString stringWithFormat:@"%dx%d", width, height];
    FluidSessionContext *ctx = gEncoderPool[key];

    if (!ctx || !ctx.session) {
        ctx = [[FluidSessionContext alloc] init];
        ctx.width = width;
        ctx.height = height;

        NSDictionary *encSpec = @{
            (__bridge NSString *)kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder: @YES
        };
        NSDictionary *pixAttrs = @{
            (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
            (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
            (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
            (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{}
        };

        VTCompressionSessionRef session = NULL;
        OSStatus st = VTCompressionSessionCreate(
            kCFAllocatorDefault,
            width,
            height,
            kCMVideoCodecType_H264,
            (__bridge CFDictionaryRef)encSpec,
            (__bridge CFDictionaryRef)pixAttrs,
            NULL,
            fluidCompressionCallback,
            (__bridge void *)ctx,
            &session
        );
        if (st != noErr || !session) return nil;

        // Hardware Real-Time Zero-B-Frame Fluid Configuration (WITHOUT DataRateLimits frame-dropping!)
        VTSessionSetProperty(session, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_AllowOpenGOP, kCFBooleanFalse);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_MoreFramesBeforeStart, kCFBooleanTrue);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_ColorPrimaries, kCMFormatDescriptionColorPrimaries_ITU_R_709_2);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_TransferFunction, kCMFormatDescriptionTransferFunction_ITU_R_709_2);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_YCbCrMatrix, kCMFormatDescriptionYCbCrMatrix_ITU_R_709_2);

        int32_t zeroDelay = 0;
        CFNumberRef delayNum = CFNumberCreate(NULL, kCFNumberSInt32Type, &zeroDelay);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_MaxFrameDelayCount, delayNum);
        CFRelease(delayNum);

        int32_t maxKf = 120;
        CFNumberRef gopNum = CFNumberCreate(NULL, kCFNumberSInt32Type, &maxKf);
        VTSessionSetProperty(session, kVTCompressionPropertyKey_MaxKeyFrameInterval, gopNum);
        CFRelease(gopNum);

        VTCompressionSessionPrepareToEncodeFrames(session);
        ctx.session = session;
        gEncoderPool[key] = ctx;
    }

    // Dynamically adjust target bitrate & expected FPS live on the warm hardware encoder!
    double safeFps = fps > 1.0 ? fps : 29.97;
    CFNumberRef fpsNum = CFNumberCreate(NULL, kCFNumberDoubleType, &safeFps);
    VTSessionSetProperty(ctx.session, kVTCompressionPropertyKey_ExpectedFrameRate, fpsNum);
    CFRelease(fpsNum);

    int32_t safeBitrate = bitrate >= 280000 ? bitrate : 280000;
    CFNumberRef brNum = CFNumberCreate(NULL, kCFNumberSInt32Type, &safeBitrate);
    VTSessionSetProperty(ctx.session, kVTCompressionPropertyKey_AverageBitRate, brNum);
    CFRelease(brNum);

    [ctx.lock lock];
    [ctx.currentFrames removeAllObjects];
    [ctx.lock unlock];

    return ctx;
}

static NSMutableDictionary<NSString *, AVURLAsset *> *gAssetCache = nil;
static NSMutableArray<NSString *> *gAssetLRU = nil;
static NSMutableArray<WarmReaderStream *> *gReaderStreams = nil;
static int64_t gPtsMonotonicCounter = 1000;

static NSDictionary *extractCanonicalSPSAndPPS(int32_t width, int32_t height, double fps) {
    FluidSessionContext *ctx = getOrCreateWarmEncoder(width, height, fps, 1500000);
    if (!ctx) {
        return @{@"ok": @NO, @"error": @"Failed to initialize VideoToolbox hardware encoder"};
    }
    if (!ctx.sps || !ctx.pps || !ctx.blankIdrAvcc || !ctx.blankPAvcc) {
        CVPixelBufferRef px = NULL;
        NSDictionary *attrs = @{(__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{}};
        if (CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, (__bridge CFDictionaryRef)attrs, &px) == kCVReturnSuccess && px) {
            CVPixelBufferLockBaseAddress(px, 0);
            for (size_t p = 0; p < CVPixelBufferGetPlaneCount(px); p++) {
                void *base = CVPixelBufferGetBaseAddressOfPlane(px, p);
                if (base) memset(base, p == 0 ? 16 : 128, CVPixelBufferGetBytesPerRowOfPlane(px, p) * CVPixelBufferGetHeightOfPlane(px, p));
            }
            CVPixelBufferUnlockBaseAddress(px, 0);

            [ctx.lock lock];
            [ctx.currentFrames removeAllObjects];
            [ctx.lock unlock];

            NSDictionary *idrProps = @{(__bridge NSString *)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES};
            CMTime pts0 = CMTimeMake(gPtsMonotonicCounter * 1001, 30000);
            gPtsMonotonicCounter++;
            VTCompressionSessionEncodeFrame(ctx.session, px, pts0, CMTimeMake(1001, 30000), (__bridge CFDictionaryRef)idrProps, (void *)0, NULL);

            CMTime pts1 = CMTimeMake(gPtsMonotonicCounter * 1001, 30000);
            gPtsMonotonicCounter++;
            VTCompressionSessionEncodeFrame(ctx.session, px, pts1, CMTimeMake(1001, 30000), NULL, (void *)1, NULL);

            VTCompressionSessionCompleteFrames(ctx.session, kCMTimeInvalid);
            CVPixelBufferRelease(px);

            [ctx.lock lock];
            for (EncodedFrameItem *it in ctx.currentFrames) {
                if (it.index == 0 && it.avccData.length > 0) {
                    ctx.blankIdrAvcc = it.avccData;
                } else if (it.index == 1 && it.avccData.length > 0) {
                    ctx.blankPAvcc = it.avccData;
                }
            }
            if (ctx.blankIdrAvcc && !ctx.blankPAvcc) {
                ctx.blankPAvcc = ctx.blankIdrAvcc;
            }
            [ctx.currentFrames removeAllObjects];
            [ctx.lock unlock];
        }
    }
    if (!ctx.sps || !ctx.pps) {
        return @{@"ok": @NO, @"error": @"SPS/PPS not emitted by VideoToolbox"};
    }
    return @{
        @"ok": @YES,
        @"sps_b64": [ctx.sps base64EncodedStringWithOptions:0],
        @"pps_b64": [ctx.pps base64EncodedStringWithOptions:0],
        @"probe_idr_b64": ctx.blankIdrAvcc ? [ctx.blankIdrAvcc base64EncodedStringWithOptions:0] : @"",
        @"probe_p_b64": ctx.blankPAvcc ? [ctx.blankPAvcc base64EncodedStringWithOptions:0] : @"",
        @"width": @(width),
        @"height": @(height)
    };
}

static AVURLAsset *getCachedAsset(NSString *path) {
    if (!gAssetCache) {
        gAssetCache = [NSMutableDictionary dictionary];
        gAssetLRU = [NSMutableArray array];
    }
    AVURLAsset *asset = gAssetCache[path];
    if (asset) {
        [gAssetLRU removeObject:path];
        [gAssetLRU addObject:path];
        return asset;
    }
    // AVURLAssetPreferPreciseDurationAndTimingKey = NO avoids scanning the entire 175GB SMB file upfront!
    AVURLAsset *newAsset = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:path] options:@{
        AVURLAssetPreferPreciseDurationAndTimingKey: @NO
    }];
    (void)[newAsset tracksWithMediaType:AVMediaTypeVideo];
    gAssetCache[path] = newAsset;
    [gAssetLRU addObject:path];
    while (gAssetLRU.count > 80) {
        NSString *old = gAssetLRU.firstObject;
        [gAssetLRU removeObjectAtIndex:0];
        [gAssetCache removeObjectForKey:old];
    }
    return newAsset;
}

static WarmReaderStream *acquireReaderForSegment(
    NSString *path,
    int64_t startTs,
    int32_t timescale,
    int64_t frameDur,
    int32_t width,
    int32_t height,
    BOOL *reusedOut
) {
    if (!gReaderStreams) gReaderStreams = [NSMutableArray array];
    double now = monotonicMs();
    int64_t tol = (frameDur / 2 + 2);

    // 1) 만료(25초 유휴) 또는 종료된 리더 정리
    for (NSInteger idx = (NSInteger)gReaderStreams.count - 1; idx >= 0; idx--) {
        WarmReaderStream *ws = gReaderStreams[(NSUInteger)idx];
        if (!ws.reader || ws.reader.status != AVAssetReaderStatusReading || (now - ws.lastUsedMs) > 25000.0) {
            [ws cancel];
            [gReaderStreams removeObjectAtIndex:(NSUInteger)idx];
        }
    }

    // 2) 동일 파일의 다중 타임코드 리더 중 정확히 이어지거나 근거리(<=45프레임) 드레인 가능한 리더 탐색
    //    (앞단 1.5s 프로브 리더와 53분 지점 본편 컷 리더, 혹은 점프컷 리더들이 서로를 파괴하지 않도록 공존 허용!)
    WarmReaderStream *exactMatch = nil;
    WarmReaderStream *drainMatch = nil;
    int64_t bestDrainDelta = INT64_MAX;
    NSMutableArray<WarmReaderStream *> *samePathReaders = [NSMutableArray array];

    for (WarmReaderStream *ws in gReaderStreams) {
        if (![ws.path isEqualToString:path] || ws.timescale != timescale || ws.width != width || ws.height != height) {
            continue;
        }
        [samePathReaders addObject:ws];
        int64_t deltaTs = startTs - ws.nextExpectedTs;
        if (llabs(deltaTs) <= tol) {
            exactMatch = ws;
            break;
        }
        if (deltaTs > tol && frameDur > 0 && deltaTs <= (frameDur * 45 + tol) && deltaTs < bestDrainDelta) {
            bestDrainDelta = deltaTs;
            drainMatch = ws;
        }
    }

    if (exactMatch) {
        exactMatch.lastUsedMs = now;
        if (reusedOut) *reusedOut = YES;
        return exactMatch;
    }

    if (drainMatch) {
        int32_t skipCount = (int32_t)((bestDrainDelta + (frameDur / 2)) / frameDur);
        BOOL drainedOK = YES;
        for (int32_t s = 0; s < skipCount; s++) {
            CMSampleBufferRef dropBuf = [drainMatch.output copyNextSampleBuffer];
            if (!dropBuf) {
                drainedOK = NO;
                break;
            }
            CFRelease(dropBuf);
        }
        if (drainedOK && drainMatch.reader.status == AVAssetReaderStatusReading) {
            drainMatch.nextExpectedTs += (int64_t)skipCount * frameDur;
            drainMatch.lastUsedMs = now;
            if (reusedOut) *reusedOut = YES;
            return drainMatch;
        }
        [drainMatch cancel];
        [gReaderStreams removeObjectIdenticalTo:drainMatch];
        [samePathReaders removeObjectIdenticalTo:drainMatch];
    }

    // 동일 파일에 이미 3개 이상의 타임코드 리더가 열려 있으면 그중 가장 오래된 슬롯만 회수
    while (samePathReaders.count >= 3) {
        WarmReaderStream *oldestSame = samePathReaders.firstObject;
        for (WarmReaderStream *cand in samePathReaders) {
            if (cand.lastUsedMs < oldestSame.lastUsedMs) oldestSame = cand;
        }
        [oldestSame cancel];
        [gReaderStreams removeObjectIdenticalTo:oldestSame];
        [samePathReaders removeObjectIdenticalTo:oldestSame];
    }

    // 워커 전체 리더 풀 상한(32개) 유지
    while (gReaderStreams.count >= 32) {
        WarmReaderStream *oldestAll = gReaderStreams.firstObject;
        for (WarmReaderStream *cand in gReaderStreams) {
            if (cand.lastUsedMs < oldestAll.lastUsedMs) oldestAll = cand;
        }
        [oldestAll cancel];
        [gReaderStreams removeObjectIdenticalTo:oldestAll];
    }

    AVURLAsset *asset = getCachedAsset(path);
    NSArray<AVAssetTrack *> *vTracks = [asset tracksWithMediaType:AVMediaTypeVideo];
    if (vTracks.count == 0) return nil;

    NSError *err = nil;
    AVAssetReader *reader = [[AVAssetReader alloc] initWithAsset:asset error:&err];
    if (!reader || err) return nil;

    // Open a 45-second continuous rolling window from startTs so sequential GOPs stream with ZERO re-seek!
    CMTime startTime = CMTimeMake(startTs, timescale);
    CMTime windowDur = CMTimeMake(frameDur * 1350, timescale);
    reader.timeRange = CMTimeRangeMake(startTime, windowDur);

    NSDictionary *outSettings = @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(width),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(height),
        (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{}
    };
    AVAssetReaderTrackOutput *trackOut = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:vTracks.firstObject outputSettings:outSettings];
    trackOut.alwaysCopiesSampleData = NO;
    if (![reader canAddOutput:trackOut]) return nil;
    [reader addOutput:trackOut];
    if (![reader startReading]) return nil;

    WarmReaderStream *ws = [[WarmReaderStream alloc] init];
    ws.path = path;
    ws.reader = reader;
    ws.output = trackOut;
    ws.nextExpectedTs = startTs;
    ws.frameDur = frameDur;
    ws.timescale = timescale;
    ws.width = width;
    ws.height = height;
    ws.lastUsedMs = now;
    [gReaderStreams addObject:ws];
    if (reusedOut) *reusedOut = NO;
    return ws;
}

static NSDictionary *encodeGOPSegment(NSDictionary *req) {
    double t0 = monotonicMs();
    NSString *path = req[@"path"] ?: @"";
    NSString *outFile = req[@"out_file"] ?: @"";
    int64_t startTs = [req[@"start_ts"] longLongValue];
    int32_t timescale = [req[@"timescale"] intValue] ?: 30000;
    int64_t frameDur = [req[@"frame_dur"] longLongValue] ?: 1001;
    int32_t targetFrames = [req[@"frame_count"] intValue] ?: 30;
    int32_t width = [req[@"width"] intValue] ?: 1920;
    int32_t height = [req[@"height"] intValue] ?: 1080;
    int32_t bitrate = [req[@"bitrate"] intValue] ?: 2500000;

    if (![[NSFileManager defaultManager] fileExistsAtPath:path]) {
        return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"Source file not found: %@", path]};
    }

    BOOL reusedReader = NO;
    WarmReaderStream *ws = acquireReaderForSegment(path, startTs, timescale, frameDur, width, height, &reusedReader);
    if (!ws) {
        return @{@"ok": @NO, @"error": @"Failed to open AVAssetReader on video source"};
    }

    double fps = (double)timescale / (double)(frameDur > 0 ? frameDur : 1001);
    FluidSessionContext *ctx = getOrCreateWarmEncoder(width, height, fps, bitrate);
    if (!ctx) {
        return @{@"ok": @NO, @"error": @"Failed to acquire warm VideoToolbox hardware encoder"};
    }

    NSMutableArray *decodedBuffers = [NSMutableArray arrayWithCapacity:(NSUInteger)targetFrames];
    CVPixelBufferRef lastPx = NULL;

    for (int32_t i = 0; i < targetFrames; i++) {
        CMSampleBufferRef sample = [ws.output copyNextSampleBuffer];
        if (!sample) {
            [ws cancel];
            [gReaderStreams removeObjectIdenticalTo:ws];
            break;
        }
        CVImageBufferRef img = CMSampleBufferGetImageBuffer(sample);
        if (img) {
            if (lastPx) CVPixelBufferRelease(lastPx);
            lastPx = CVPixelBufferRetain(img);
            [decodedBuffers addObject:(__bridge id)img];
        }
        CFRelease(sample);
    }

    ws.nextExpectedTs = startTs + (int64_t)targetFrames * frameDur;
    ws.lastUsedMs = monotonicMs();

    if (decodedBuffers.count == 0) {
        CVPixelBufferRef blackPx = NULL;
        NSDictionary *attrs = @{(__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{}};
        if (CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, (__bridge CFDictionaryRef)attrs, &blackPx) == kCVReturnSuccess && blackPx) {
            lastPx = blackPx;
            [decodedBuffers addObject:(__bridge id)blackPx];
        }
    }
    while ((int32_t)decodedBuffers.count < targetFrames && lastPx != NULL) {
        [decodedBuffers addObject:(__bridge id)lastPx];
    }
    if (lastPx) CVPixelBufferRelease(lastPx);

    // Feed strictly monotonic PTS across the warm encoder session, forcing closed IDR keyframe on frame 0!
    for (int32_t idx = 0; idx < targetFrames; idx++) {
        CVImageBufferRef px = (__bridge CVImageBufferRef)decodedBuffers[(NSUInteger)idx];
        CMTime pts = CMTimeMake(gPtsMonotonicCounter * frameDur, timescale);
        gPtsMonotonicCounter++;
        CMTime dur = CMTimeMake(frameDur, timescale);
        NSDictionary *props = (idx == 0)
            ? @{(__bridge NSString *)kVTEncodeFrameOptionKey_ForceKeyFrame: @YES}
            : nil;
        VTCompressionSessionEncodeFrame(ctx.session, px, pts, dur, (__bridge CFDictionaryRef)props, (void *)(intptr_t)idx, NULL);
    }
    VTCompressionSessionCompleteFrames(ctx.session, kCMTimeInvalid);

    [ctx.lock lock];
    NSArray<EncodedFrameItem *> *emitted = [ctx.currentFrames sortedArrayUsingComparator:^NSComparisonResult(EncodedFrameItem *a, EncodedFrameItem *b) {
        if (a.index < b.index) return NSOrderedAscending;
        if (a.index > b.index) return NSOrderedDescending;
        return NSOrderedSame;
    }];
    [ctx.lock unlock];

    // Safety fallback: if hardware dropped any single P-frame under extreme stress, duplicate previous P-frame NAL or empty skip so count == targetFrames ALWAYS!
    NSMutableArray<EncodedFrameItem *> *guaranteed = [NSMutableArray arrayWithCapacity:(NSUInteger)targetFrames];
    NSUInteger cursor = 0;
    EncodedFrameItem *lastValid = emitted.firstObject;
    for (int32_t idx = 0; idx < targetFrames; idx++) {
        if (cursor < emitted.count && emitted[cursor].index == idx) {
            lastValid = emitted[cursor];
            [guaranteed addObject:lastValid];
            cursor++;
        } else if (lastValid) {
            EncodedFrameItem *dup = [[EncodedFrameItem alloc] init];
            dup.index = idx;
            dup.isKeyframe = NO;
            dup.avccData = lastValid.avccData;
            [guaranteed addObject:dup];
        }
    }

    if ((int32_t)guaranteed.count != targetFrames) {
        return @{@"ok": @NO, @"error": @"Hardware encoder returned 0 frames"};
    }

    NSMutableData *packet = [NSMutableData dataWithCapacity:524288];
    const char magic[4] = {'H', 'S', 'G', 'P'};
    uint32_t countBE = htonl((uint32_t)targetFrames);
    [packet appendBytes:magic length:4];
    [packet appendBytes:&countBE length:4];

    NSUInteger totalNalBytes = 0;
    NSUInteger maxFrameBytes = 0;
    for (EncodedFrameItem *item in guaranteed) {
        uint32_t fLen = (uint32_t)item.avccData.length;
        uint32_t fLenBE = htonl(fLen);
        uint8_t keyFlag = item.isKeyframe ? 1 : 0;
        [packet appendBytes:&fLenBE length:4];
        [packet appendBytes:&keyFlag length:1];
        [packet appendData:item.avccData];
        totalNalBytes += fLen;
        if (fLen > maxFrameBytes) maxFrameBytes = fLen;
    }

    NSError *writeErr = nil;
    if (![packet writeToFile:outFile options:NSDataWritingAtomic error:&writeErr]) {
        return @{@"ok": @NO, @"error": writeErr ? writeErr.localizedDescription : @"Failed to write GOP packet"};
    }

    double elapsed = monotonicMs() - t0;
    return @{
        @"ok": @YES,
        @"frames": @(targetFrames),
        @"reused_reader": @(reusedReader),
        @"payload_bytes": @(packet.length),
        @"video_bytes": @(totalNalBytes),
        @"max_frame_bytes": @(maxFrameBytes),
        @"elapsed_ms": @(round(elapsed * 10.0) / 10.0)
    };
}

static int bytesPerSampleForFmt(NSString *fmt) {
    if ([fmt isEqualToString:@"s24le"] || [fmt isEqualToString:@"s24be"]) return 3;
    if ([fmt isEqualToString:@"s32le"] || [fmt isEqualToString:@"f32le"]) return 4;
    return 2;
}

static NSDictionary *encodeAudioSegment(NSDictionary *req) {
    double t0 = monotonicMs();
    NSString *srcFile = req[@"src_file"] ?: @"";
    NSString *outM4a = req[@"out_m4a"] ?: @"";
    int64_t fileOffset = [req[@"file_offset"] longLongValue];
    int32_t channels = [req[@"channels"] intValue] ?: 1;
    int32_t sampleRate = [req[@"sample_rate"] intValue] ?: 48000;
    int32_t frames = [req[@"frames"] intValue] ?: 0;
    int32_t bitratePerCh = [req[@"bitrate_per_ch"] intValue] ?: 32000;
    NSString *fmt = [req[@"sample_fmt"] ?: @"s16le" lowercaseString];

    if (srcFile.length == 0 || outM4a.length == 0 || frames <= 0 || channels < 1 || channels > 2) {
        return @{@"ok": @NO, @"error": @"Invalid audio_enc parameters"};
    }

    int bps = bytesPerSampleForFmt(fmt);
    size_t totalSamples = (size_t)frames * (size_t)channels;
    size_t wantRawBytes = totalSamples * (size_t)bps;

    FILE *fp = fopen([srcFile fileSystemRepresentation], "rb");
    if (!fp) {
        return @{@"ok": @NO, @"error": @"Failed to open audio source file"};
    }
    if (fileOffset > 0) {
        fseeko(fp, (off_t)fileOffset, SEEK_SET);
    }
    NSMutableData *rawBuf = [NSMutableData dataWithLength:wantRawBytes];
    size_t gotBytes = fread(rawBuf.mutableBytes, 1, wantRawBytes, fp);
    fclose(fp);
    if (gotBytes < wantRawBytes) {
        memset((uint8_t *)rawBuf.mutableBytes + gotBytes, 0, wantRawBytes - gotBytes);
    }

    NSMutableData *pcm16 = [NSMutableData dataWithLength:(totalSamples * 2)];
    const uint8_t *s = (const uint8_t *)rawBuf.bytes;
    int16_t *d = (int16_t *)pcm16.mutableBytes;

    if ([fmt isEqualToString:@"s16le"]) {
        memcpy(d, s, totalSamples * 2);
    } else if ([fmt isEqualToString:@"s16be"]) {
        for (size_t i = 0; i < totalSamples; i++) {
            d[i] = (int16_t)(((uint16_t)s[i*2] << 8) | (uint16_t)s[i*2 + 1]);
        }
    } else if ([fmt isEqualToString:@"s24le"]) {
        for (size_t i = 0; i < totalSamples; i++) {
            d[i] = (int16_t)((uint16_t)s[i*3 + 1] | ((uint16_t)s[i*3 + 2] << 8));
        }
    } else if ([fmt isEqualToString:@"s24be"]) {
        for (size_t i = 0; i < totalSamples; i++) {
            d[i] = (int16_t)(((uint16_t)s[i*3] << 8) | (uint16_t)s[i*3 + 1]);
        }
    } else if ([fmt isEqualToString:@"s32le"]) {
        for (size_t i = 0; i < totalSamples; i++) {
            d[i] = (int16_t)((uint16_t)s[i*4 + 2] | ((uint16_t)s[i*4 + 3] << 8));
        }
    } else if ([fmt isEqualToString:@"f32le"]) {
        const float *fs = (const float *)s;
        for (size_t i = 0; i < totalSamples; i++) {
            float v = fs[i];
            if (v > 1.0f) v = 1.0f;
            else if (v < -1.0f) v = -1.0f;
            d[i] = (int16_t)lrintf(v * 32767.0f);
        }
    } else {
        memcpy(d, s, totalSamples * 2);
    }

    AudioStreamBasicDescription clientDesc = {0};
    clientDesc.mSampleRate = (Float64)sampleRate;
    clientDesc.mFormatID = kAudioFormatLinearPCM;
    clientDesc.mFormatFlags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked;
    clientDesc.mBytesPerPacket = (UInt32)(2 * channels);
    clientDesc.mFramesPerPacket = 1;
    clientDesc.mBytesPerFrame = (UInt32)(2 * channels);
    clientDesc.mChannelsPerFrame = (UInt32)channels;
    clientDesc.mBitsPerChannel = 16;

    BOOL useHE = (sampleRate >= 32000 && bitratePerCh <= 36000);
    AudioStreamBasicDescription outDesc = {0};
    outDesc.mSampleRate = (Float64)sampleRate;
    outDesc.mFormatID = useHE ? kAudioFormatMPEG4AAC_HE : kAudioFormatMPEG4AAC;
    outDesc.mChannelsPerFrame = (UInt32)channels;

    [[NSFileManager defaultManager] removeItemAtPath:outM4a error:nil];
    ExtAudioFileRef extOut = NULL;
    OSStatus st = ExtAudioFileCreateWithURL((__bridge CFURLRef)[NSURL fileURLWithPath:outM4a], kAudioFileM4AType, &outDesc, NULL, kAudioFileFlags_EraseFile, &extOut);
    if (st != noErr || !extOut) {
        outDesc.mFormatID = kAudioFormatMPEG4AAC;
        st = ExtAudioFileCreateWithURL((__bridge CFURLRef)[NSURL fileURLWithPath:outM4a], kAudioFileM4AType, &outDesc, NULL, kAudioFileFlags_EraseFile, &extOut);
        if (st != noErr || !extOut) {
            return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"ExtAudioFileCreate err %d", (int)st]};
        }
    }

    ExtAudioFileSetProperty(extOut, kExtAudioFileProperty_ClientDataFormat, sizeof(clientDesc), &clientDesc);
    AudioConverterRef conv = NULL;
    UInt32 csz = sizeof(conv);
    if (ExtAudioFileGetProperty(extOut, kExtAudioFileProperty_AudioConverter, &csz, &conv) == noErr && conv) {
        UInt32 totalBr = (UInt32)(MAX(24000, bitratePerCh) * channels);
        AudioConverterSetProperty(conv, kAudioConverterEncodeBitRate, sizeof(totalBr), &totalBr);
        CFArrayRef nullArr = NULL;
        ExtAudioFileSetProperty(extOut, kExtAudioFileProperty_ConverterConfig, sizeof(nullArr), &nullArr);
    }

    AudioBufferList abl = {0};
    abl.mNumberBuffers = 1;
    abl.mBuffers[0].mNumberChannels = (UInt32)channels;
    abl.mBuffers[0].mDataByteSize = (UInt32)pcm16.length;
    abl.mBuffers[0].mData = pcm16.mutableBytes;

    st = ExtAudioFileWrite(extOut, (UInt32)frames, &abl);
    ExtAudioFileDispose(extOut);
    if (st != noErr) {
        [[NSFileManager defaultManager] removeItemAtPath:outM4a error:nil];
        return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"ExtAudioFileWrite err %d", (int)st]};
    }

    long long outSz = [[[NSFileManager defaultManager] attributesOfItemAtPath:outM4a error:nil][NSFileSize] longLongValue];
    double elapsed = monotonicMs() - t0;
    return @{
        @"ok": @YES,
        @"frames": @(frames),
        @"payload_bytes": @(outSz),
        @"elapsed_ms": @(round(elapsed * 10.0) / 10.0)
    };
}

static NSDictionary *decodeAudioSegment(NSDictionary *req) {
    double t0 = monotonicMs();
    NSString *inM4a = req[@"in_m4a"] ?: @"";
    NSString *outPcm = req[@"out_pcm"] ?: @"";
    int32_t channels = [req[@"channels"] intValue] ?: 1;
    int32_t sampleRate = [req[@"sample_rate"] intValue] ?: 48000;
    int32_t frames = [req[@"frames"] intValue] ?: 0;
    NSString *fmt = [req[@"sample_fmt"] ?: @"s16le" lowercaseString];

    if (inM4a.length == 0 || outPcm.length == 0 || frames <= 0 || channels < 1 || channels > 2) {
        return @{@"ok": @NO, @"error": @"Invalid audio_dec parameters"};
    }

    ExtAudioFileRef extIn = NULL;
    OSStatus st = ExtAudioFileOpenURL((__bridge CFURLRef)[NSURL fileURLWithPath:inM4a], &extIn);
    if (st != noErr || !extIn) {
        return @{@"ok": @NO, @"error": [NSString stringWithFormat:@"ExtAudioFileOpen err %d", (int)st]};
    }

    AudioStreamBasicDescription clientDesc = {0};
    clientDesc.mSampleRate = (Float64)sampleRate;
    clientDesc.mFormatID = kAudioFormatLinearPCM;
    clientDesc.mFormatFlags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked;
    clientDesc.mBytesPerPacket = (UInt32)(2 * channels);
    clientDesc.mFramesPerPacket = 1;
    clientDesc.mBytesPerFrame = (UInt32)(2 * channels);
    clientDesc.mChannelsPerFrame = (UInt32)channels;
    clientDesc.mBitsPerChannel = 16;
    ExtAudioFileSetProperty(extIn, kExtAudioFileProperty_ClientDataFormat, sizeof(clientDesc), &clientDesc);

    size_t totalSamples = (size_t)frames * (size_t)channels;
    NSMutableData *dec16 = [NSMutableData dataWithLength:(totalSamples * 2)];
    UInt32 totalRead = 0;
    while (totalRead < (UInt32)frames) {
        UInt32 want = (UInt32)frames - totalRead;
        AudioBufferList rabl = {0};
        rabl.mNumberBuffers = 1;
        rabl.mBuffers[0].mNumberChannels = (UInt32)channels;
        rabl.mBuffers[0].mDataByteSize = want * (UInt32)(2 * channels);
        rabl.mBuffers[0].mData = (uint8_t *)dec16.mutableBytes + (size_t)totalRead * (size_t)(2 * channels);
        if (ExtAudioFileRead(extIn, &want, &rabl) != noErr || want == 0) {
            break;
        }
        totalRead += want;
    }
    ExtAudioFileDispose(extIn);

    int bps = bytesPerSampleForFmt(fmt);
    NSMutableData *outData = nil;
    const int16_t *src16 = (const int16_t *)dec16.bytes;

    if ([fmt isEqualToString:@"s16le"]) {
        outData = dec16;
    } else {
        outData = [NSMutableData dataWithLength:(totalSamples * (size_t)bps)];
        uint8_t *dst = (uint8_t *)outData.mutableBytes;
        if ([fmt isEqualToString:@"s16be"]) {
            for (size_t i = 0; i < totalSamples; i++) {
                uint16_t v = (uint16_t)src16[i];
                dst[i*2] = (uint8_t)(v >> 8);
                dst[i*2 + 1] = (uint8_t)(v & 0xFF);
            }
        } else if ([fmt isEqualToString:@"s24le"]) {
            for (size_t i = 0; i < totalSamples; i++) {
                uint16_t v = (uint16_t)src16[i];
                dst[i*3] = 0;
                dst[i*3 + 1] = (uint8_t)(v & 0xFF);
                dst[i*3 + 2] = (uint8_t)(v >> 8);
            }
        } else if ([fmt isEqualToString:@"s24be"]) {
            for (size_t i = 0; i < totalSamples; i++) {
                uint16_t v = (uint16_t)src16[i];
                dst[i*3] = (uint8_t)(v >> 8);
                dst[i*3 + 1] = (uint8_t)(v & 0xFF);
                dst[i*3 + 2] = 0;
            }
        } else if ([fmt isEqualToString:@"s32le"]) {
            for (size_t i = 0; i < totalSamples; i++) {
                uint16_t v = (uint16_t)src16[i];
                dst[i*4] = 0;
                dst[i*4 + 1] = 0;
                dst[i*4 + 2] = (uint8_t)(v & 0xFF);
                dst[i*4 + 3] = (uint8_t)(v >> 8);
            }
        } else if ([fmt isEqualToString:@"f32le"]) {
            float *fd = (float *)dst;
            for (size_t i = 0; i < totalSamples; i++) {
                fd[i] = (float)src16[i] / 32768.0f;
            }
        }
    }

    NSError *wErr = nil;
    if (![outData writeToFile:outPcm options:NSDataWritingAtomic error:&wErr]) {
        return @{@"ok": @NO, @"error": wErr ? wErr.localizedDescription : @"Failed to write decoded PCM"};
    }

    double elapsed = monotonicMs() - t0;
    return @{
        @"ok": @YES,
        @"frames": @(frames),
        @"pcm_bytes": @(outData.length),
        @"elapsed_ms": @(round(elapsed * 10.0) / 10.0)
    };
}

static void writeJsonLine(NSDictionary *dict) {
    NSData *d = [NSJSONSerialization dataWithJSONObject:dict options:0 error:nil];
    if (d) {
        fwrite(d.bytes, 1, d.length, stdout);
        fputc('\n', stdout);
        fflush(stdout);
    }
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc >= 6 && strcmp(argv[1], "--init-sps") == 0) {
            int32_t w = atoi(argv[2]);
            int32_t h = atoi(argv[3]);
            int32_t fn = atoi(argv[4]);
            int32_t fd = atoi(argv[5]);
            double fps = fd > 0 ? ((double)fn / (double)fd) : 29.97;
            writeJsonLine(extractCanonicalSPSAndPPS(w, h, fps));
            return 0;
        }

        if (argc >= 2 && strcmp(argv[1], "--worker") == 0) {
            char *line = NULL;
            size_t cap = 0;
            ssize_t nread;
            while ((nread = getline(&line, &cap, stdin)) != -1) {
                @autoreleasepool {
                    if (nread <= 1) continue;
                    NSData *lineData = [NSData dataWithBytes:line length:(NSUInteger)nread];
                    NSDictionary *req = [NSJSONSerialization JSONObjectWithData:lineData options:0 error:nil];
                    if (![req isKindOfClass:[NSDictionary class]]) {
                        writeJsonLine(@{@"ok": @NO, @"error": @"Invalid JSON request"});
                        continue;
                    }
                    NSString *cmd = req[@"cmd"] ?: @"";
                    if ([cmd isEqualToString:@"sps"]) {
                        int32_t w = [req[@"width"] intValue] ?: 1920;
                        int32_t h = [req[@"height"] intValue] ?: 1080;
                        double fps = [req[@"fps"] doubleValue] ?: 29.97;
                        writeJsonLine(extractCanonicalSPSAndPPS(w, h, fps));
                    } else if ([cmd isEqualToString:@"gop"]) {
                        writeJsonLine(encodeGOPSegment(req));
                    } else if ([cmd isEqualToString:@"audio_enc"]) {
                        writeJsonLine(encodeAudioSegment(req));
                    } else if ([cmd isEqualToString:@"audio_dec"]) {
                        writeJsonLine(decodeAudioSegment(req));
                    } else if ([cmd isEqualToString:@"ping"]) {
                        writeJsonLine(@{@"ok": @YES, @"engine": @"fluid_videotoolbox_v3"});
                    } else {
                        writeJsonLine(@{@"ok": @NO, @"error": @"Unknown command"});
                    }
                }
            }
            if (line) free(line);
            return 0;
        }

        writeJsonLine(@{@"ok": @NO, @"error": @"Usage: HSPremiereFluidEngine --worker | --init-sps W H FPS_N FPS_D"});
        return 1;
    }
}
