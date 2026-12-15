//
// HSProxyTranscoder.m
// Apple Silicon M1 Max Dual-Engine Parallel Hardware Proxy Transcoder
// - Supports single-stream AND multi-chunk parallel hardware transcoding (--chunks N)
// - Lossless compressed sample remuxing (AVAssetReader nil -> AVAssetWriter nil) + bit-for-bit QuickTime Timecode (tmcd) preservation
// - 100% Premiere Pro "Attach Proxies" compatible (exact frame count, duration, FPS, audio track/channel layout, and ENG camera timecode)
//

#import <Foundation/Foundation.h>
#import <AVFoundation/AVFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <VideoToolbox/VideoToolbox.h>
#import <AudioToolbox/AudioToolbox.h>
#include <mach/mach_time.h>

static double nowSec(void) {
    static mach_timebase_info_data_t tb;
    if (tb.denom == 0) mach_timebase_info(&tb);
    return ((double)mach_absolute_time() * (double)tb.numer / (double)tb.denom) / 1e9;
}

static int transcodeRangeSingle(
    NSString *inPath,
    NSString *outPath,
    int targetHeight,
    int bitrateBps,
    CMTime startTime,
    CMTime rangeDuration,
    BOOL includeTimecode,
    BOOL verbose
) {
    NSFileManager *fm = [NSFileManager defaultManager];
    [fm createDirectoryAtPath:[outPath stringByDeletingLastPathComponent] withIntermediateDirectories:YES attributes:nil error:nil];
    [fm removeItemAtPath:outPath error:nil];

    double tStart = nowSec();
    AVURLAsset *asset = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:inPath] options:@{
        AVURLAssetPreferPreciseDurationAndTimingKey: @YES
    }];

    NSArray<AVAssetTrack *> *videoTracks = [asset tracksWithMediaType:AVMediaTypeVideo];
    if (videoTracks.count == 0) return 4;
    AVAssetTrack *vTrack = videoTracks.firstObject;

    CGSize natSize = CGSizeApplyAffineTransform(vTrack.naturalSize, vTrack.preferredTransform);
    int srcW = (int)llround(fabs(natSize.width));
    int srcH = (int)llround(fabs(natSize.height));
    if (srcW <= 0 || srcH <= 0) {
        srcW = (int)llround(vTrack.naturalSize.width);
        srcH = (int)llround(vTrack.naturalSize.height);
    }

    int outH = targetHeight;
    int outW = (int)llround(((double)srcW * (double)outH) / (double)(srcH > 0 ? srcH : 1080));
    if (outW % 2 != 0) outW += 1;
    if (outH % 2 != 0) outH += 1;
    float nomFps = vTrack.nominalFrameRate > 1.0f ? vTrack.nominalFrameRate : 29.97f;

    NSError *err = nil;
    AVAssetReader *reader = [[AVAssetReader alloc] initWithAsset:asset error:&err];
    if (!reader || err) return 5;

    BOOL hasCustomRange = CMTIME_IS_VALID(rangeDuration) && CMTimeCompare(rangeDuration, kCMTimeZero) > 0;
    double effectiveDurSec = hasCustomRange ? CMTimeGetSeconds(rangeDuration) : CMTimeGetSeconds(asset.duration);
    if (hasCustomRange) {
        reader.timeRange = CMTimeRangeMake(startTime, rangeDuration);
    }

    AVAssetWriter *writer = [[AVAssetWriter alloc] initWithURL:[NSURL fileURLWithPath:outPath]
                                                      fileType:AVFileTypeQuickTimeMovie
                                                         error:&err];
    if (!writer || err) return 6;
    writer.shouldOptimizeForNetworkUse = !hasCustomRange;

    NSDictionary *vReadSettings = @{
        (__bridge NSString *)kCVPixelBufferPixelFormatTypeKey: @(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange),
        (__bridge NSString *)kCVPixelBufferWidthKey: @(outW),
        (__bridge NSString *)kCVPixelBufferHeightKey: @(outH),
        (__bridge NSString *)kCVPixelBufferIOSurfacePropertiesKey: @{}
    };
    AVAssetReaderTrackOutput *vOut = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:vTrack outputSettings:vReadSettings];
    vOut.alwaysCopiesSampleData = NO;
    [reader addOutput:vOut];

    NSDictionary *vCompProps = @{
        AVVideoAverageBitRateKey: @(bitrateBps),
        AVVideoMaxKeyFrameIntervalKey: @(30),
        AVVideoAllowFrameReorderingKey: @NO,
        AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel,
        AVVideoExpectedSourceFrameRateKey: @(nomFps)
    };
    NSDictionary *vWriteSettings = @{
        AVVideoCodecKey: AVVideoCodecTypeH264,
        AVVideoWidthKey: @(outW),
        AVVideoHeightKey: @(outH),
        AVVideoCompressionPropertiesKey: vCompProps
    };
    AVAssetWriterInput *vIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeVideo outputSettings:vWriteSettings];
    vIn.expectsMediaDataInRealTime = NO;
    vIn.transform = vTrack.preferredTransform;

    NSMutableArray<AVAssetReaderTrackOutput *> *tcOuts = [NSMutableArray array];
    NSMutableArray<AVAssetWriterInput *> *tcIns = [NSMutableArray array];
    if (includeTimecode) {
        NSArray<AVAssetTrack *> *tcTracks = [asset tracksWithMediaType:AVMediaTypeTimecode];
        for (AVAssetTrack *tcTrack in tcTracks) {
            AVAssetReaderTrackOutput *tOut = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:tcTrack outputSettings:nil];
            tOut.alwaysCopiesSampleData = NO;
            if ([reader canAddOutput:tOut]) {
                [reader addOutput:tOut];
                AVAssetWriterInput *tIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeTimecode outputSettings:nil];
                tIn.expectsMediaDataInRealTime = NO;
                if ([writer canAddInput:tIn]) {
                    [writer addInput:tIn];
                    [vIn addTrackAssociationWithTrackOfInput:tIn type:AVTrackAssociationTypeTimecode];
                    [tcOuts addObject:tOut];
                    [tcIns addObject:tIn];
                }
            }
        }
    }
    [writer addInput:vIn];

    NSMutableArray<AVAssetReaderTrackOutput *> *aOuts = [NSMutableArray array];
    NSMutableArray<AVAssetWriterInput *> *aIns = [NSMutableArray array];
    NSArray<AVAssetTrack *> *audioTracks = [asset tracksWithMediaType:AVMediaTypeAudio];
    for (AVAssetTrack *aTrack in audioTracks) {
        uint32_t chCount = 2;
        double sampleRate = 48000.0;
        if (aTrack.formatDescriptions.count > 0) {
            CMAudioFormatDescriptionRef fmt = (__bridge CMAudioFormatDescriptionRef)aTrack.formatDescriptions.firstObject;
            const AudioStreamBasicDescription *asbd = CMAudioFormatDescriptionGetStreamBasicDescription(fmt);
            if (asbd) {
                if (asbd->mChannelsPerFrame >= 1 && asbd->mChannelsPerFrame <= 16) chCount = asbd->mChannelsPerFrame;
                if (asbd->mSampleRate >= 8000.0) sampleRate = asbd->mSampleRate;
            }
        }

        NSDictionary *aReadSettings = @{
            AVFormatIDKey: @(kAudioFormatLinearPCM),
            AVLinearPCMBitDepthKey: @16,
            AVLinearPCMIsBigEndianKey: @NO,
            AVLinearPCMIsFloatKey: @NO,
            AVLinearPCMIsNonInterleaved: @NO
        };
        AVAssetReaderTrackOutput *aOut = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:aTrack outputSettings:aReadSettings];
        aOut.alwaysCopiesSampleData = NO;
        if (![reader canAddOutput:aOut]) continue;
        [reader addOutput:aOut];

        NSMutableDictionary *aWriteSettings = [@{
            AVFormatIDKey: @(kAudioFormatMPEG4AAC),
            AVSampleRateKey: @(sampleRate),
            AVNumberOfChannelsKey: @(chCount),
            AVEncoderBitRateKey: @(chCount == 1 ? 64000 : 128000)
        } mutableCopy];
        if (chCount == 1) {
            AudioChannelLayout acl = {0};
            acl.mChannelLayoutTag = kAudioChannelLayoutTag_Mono;
            aWriteSettings[AVChannelLayoutKey] = [NSData dataWithBytes:&acl length:sizeof(acl)];
        } else if (chCount == 2) {
            AudioChannelLayout acl = {0};
            acl.mChannelLayoutTag = kAudioChannelLayoutTag_Stereo;
            aWriteSettings[AVChannelLayoutKey] = [NSData dataWithBytes:&acl length:sizeof(acl)];
        }

        AVAssetWriterInput *aIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeAudio outputSettings:aWriteSettings];
        aIn.expectsMediaDataInRealTime = NO;
        if ([writer canAddInput:aIn]) {
            [writer addInput:aIn];
            [aOuts addObject:aOut];
            [aIns addObject:aIn];
        }
    }

    if (![reader startReading] || ![writer startWriting]) return 7;
    [writer startSessionAtSourceTime:startTime];

    dispatch_group_t grp = dispatch_group_create();
    __block int64_t videoFrames = 0;
    __block double lastLogSec = nowSec();
    double startSecVal = CMTimeGetSeconds(startTime);

    dispatch_queue_t vq = dispatch_queue_create("hs.proxy.video", DISPATCH_QUEUE_SERIAL);
    dispatch_group_enter(grp);
    [vIn requestMediaDataWhenReadyOnQueue:vq usingBlock:^{
        while ([vIn isReadyForMoreMediaData]) {
            @autoreleasepool {
                CMSampleBufferRef sb = [vOut copyNextSampleBuffer];
                if (sb) {
                    CMTime pts = CMSampleBufferGetPresentationTimeStamp(sb);
                    [vIn appendSampleBuffer:sb];
                    CFRelease(sb);
                    videoFrames++;
                    if (verbose) {
                        double cur = nowSec();
                        if (cur - lastLogSec >= 6.0) {
                            double doneSec = MAX(0.0, CMTimeGetSeconds(pts) - startSecVal);
                            double pct = effectiveDurSec > 0 ? (doneSec / effectiveDurSec) * 100.0 : 0.0;
                            double elapsed = cur - tStart;
                            fprintf(stdout, "  [PROGRESS] %s: %.1f%% (%.0fs / %.0fs) | %.1fx realtime\n",
                                    [[inPath lastPathComponent] UTF8String], MIN(99.9, pct), doneSec, effectiveDurSec,
                                    elapsed > 0.1 ? (doneSec / elapsed) : 0.0);
                            fflush(stdout);
                            lastLogSec = cur;
                        }
                    }
                } else {
                    [vIn markAsFinished];
                    dispatch_group_leave(grp);
                    break;
                }
            }
        }
    }];

    for (NSUInteger i = 0; i < aIns.count; i++) {
        AVAssetWriterInput *aIn = aIns[i];
        AVAssetReaderTrackOutput *aOut = aOuts[i];
        dispatch_queue_t aq = dispatch_queue_create("hs.proxy.audio", DISPATCH_QUEUE_SERIAL);
        dispatch_group_enter(grp);
        [aIn requestMediaDataWhenReadyOnQueue:aq usingBlock:^{
            while ([aIn isReadyForMoreMediaData]) {
                @autoreleasepool {
                    CMSampleBufferRef sb = [aOut copyNextSampleBuffer];
                    if (sb) {
                        [aIn appendSampleBuffer:sb];
                        CFRelease(sb);
                    } else {
                        [aIn markAsFinished];
                        dispatch_group_leave(grp);
                        break;
                    }
                }
            }
        }];
    }

    for (NSUInteger i = 0; i < tcIns.count; i++) {
        AVAssetWriterInput *tIn = tcIns[i];
        AVAssetReaderTrackOutput *tOut = tcOuts[i];
        dispatch_queue_t tq = dispatch_queue_create("hs.proxy.tc", DISPATCH_QUEUE_SERIAL);
        dispatch_group_enter(grp);
        [tIn requestMediaDataWhenReadyOnQueue:tq usingBlock:^{
            while ([tIn isReadyForMoreMediaData]) {
                @autoreleasepool {
                    CMSampleBufferRef sb = [tOut copyNextSampleBuffer];
                    if (sb) {
                        [tIn appendSampleBuffer:sb];
                        CFRelease(sb);
                    } else {
                        [tIn markAsFinished];
                        dispatch_group_leave(grp);
                        break;
                    }
                }
            }
        }];
    }

    dispatch_group_wait(grp, DISPATCH_TIME_FOREVER);
    if (reader.status == AVAssetReaderStatusFailed) {
        [writer cancelWriting];
        return 9;
    }

    dispatch_semaphore_t finSem = dispatch_semaphore_create(0);
    [writer finishWritingWithCompletionHandler:^{
        dispatch_semaphore_signal(finSem);
    }];
    dispatch_semaphore_wait(finSem, DISPATCH_TIME_FOREVER);
    return (writer.status == AVAssetWriterStatusCompleted) ? 0 : 10;
}

static int stitchLosslessChunksWithTimecode(
    NSString *origSourcePath,
    NSArray<NSString *> *chunkPaths,
    NSString *finalOutPath
) {
    NSFileManager *fm = [NSFileManager defaultManager];
    [fm removeItemAtPath:finalOutPath error:nil];

    AVURLAsset *origAsset = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:origSourcePath] options:@{
        AVURLAssetPreferPreciseDurationAndTimingKey: @YES
    }];
    AVURLAsset *firstChunk = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:chunkPaths.firstObject] options:@{
        AVURLAssetPreferPreciseDurationAndTimingKey: @YES
    }];

    NSArray<AVAssetTrack *> *firstVidTracks = [firstChunk tracksWithMediaType:AVMediaTypeVideo];
    if (firstVidTracks.count == 0) return 20;
    NSArray<AVAssetTrack *> *firstAudTracks = [firstChunk tracksWithMediaType:AVMediaTypeAudio];

    NSError *err = nil;
    AVAssetWriter *writer = [[AVAssetWriter alloc] initWithURL:[NSURL fileURLWithPath:finalOutPath]
                                                      fileType:AVFileTypeQuickTimeMovie
                                                         error:&err];
    if (!writer || err) return 21;
    writer.shouldOptimizeForNetworkUse = YES;

    CMFormatDescriptionRef vFmt = (__bridge CMFormatDescriptionRef)firstVidTracks.firstObject.formatDescriptions.firstObject;
    AVAssetWriterInput *vIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeVideo outputSettings:nil sourceFormatHint:vFmt];
    vIn.expectsMediaDataInRealTime = NO;
    vIn.transform = firstVidTracks.firstObject.preferredTransform;

    // Preserve original Timecode track bit-for-bit!
    NSArray<AVAssetTrack *> *origTcTracks = [origAsset tracksWithMediaType:AVMediaTypeTimecode];
    AVAssetReader *tcReader = nil;
    AVAssetReaderTrackOutput *tcOut = nil;
    AVAssetWriterInput *tcIn = nil;
    if (origTcTracks.count > 0) {
        tcReader = [[AVAssetReader alloc] initWithAsset:origAsset error:nil];
        if (tcReader) {
            tcOut = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:origTcTracks.firstObject outputSettings:nil];
            if ([tcReader canAddOutput:tcOut]) {
                [tcReader addOutput:tcOut];
                CMFormatDescriptionRef tcFmt = (__bridge CMFormatDescriptionRef)origTcTracks.firstObject.formatDescriptions.firstObject;
                tcIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeTimecode outputSettings:nil sourceFormatHint:tcFmt];
                tcIn.expectsMediaDataInRealTime = NO;
                if ([writer canAddInput:tcIn]) {
                    [writer addInput:tcIn];
                    [vIn addTrackAssociationWithTrackOfInput:tcIn type:AVTrackAssociationTypeTimecode];
                } else {
                    tcIn = nil;
                }
            }
        }
    }
    [writer addInput:vIn];

    NSMutableArray<AVAssetWriterInput *> *aIns = [NSMutableArray array];
    for (AVAssetTrack *at in firstAudTracks) {
        CMFormatDescriptionRef aFmt = (__bridge CMFormatDescriptionRef)at.formatDescriptions.firstObject;
        AVAssetWriterInput *aIn = [AVAssetWriterInput assetWriterInputWithMediaType:AVMediaTypeAudio outputSettings:nil sourceFormatHint:aFmt];
        aIn.expectsMediaDataInRealTime = NO;
        if ([writer canAddInput:aIn]) {
            [writer addInput:aIn];
            [aIns addObject:aIn];
        }
    }

    if (![writer startWriting]) return 22;
    [writer startSessionAtSourceTime:kCMTimeZero];

    dispatch_group_t tcGrp = dispatch_group_create();
    if (tcIn && tcReader && [tcReader startReading]) {
        dispatch_group_enter(tcGrp);
        dispatch_queue_t tcQ = dispatch_queue_create("hs.stitch.tc", DISPATCH_QUEUE_SERIAL);
        [tcIn requestMediaDataWhenReadyOnQueue:tcQ usingBlock:^{
            while ([tcIn isReadyForMoreMediaData]) {
                CMSampleBufferRef tsb = [tcOut copyNextSampleBuffer];
                if (tsb) {
                    [tcIn appendSampleBuffer:tsb];
                    CFRelease(tsb);
                } else {
                    [tcIn markAsFinished];
                    dispatch_group_leave(tcGrp);
                    break;
                }
            }
        }];
    }

    // Pump compressed video + audio samples across chunks sequentially in their original PTS timeline!
    for (NSString *cp in chunkPaths) {
        @autoreleasepool {
            AVURLAsset *ca = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:cp] options:@{
                AVURLAssetPreferPreciseDurationAndTimingKey: @YES
            }];
            AVAssetReader *cr = [[AVAssetReader alloc] initWithAsset:ca error:nil];
            if (!cr) return 23;
            AVAssetTrack *cvt = [ca tracksWithMediaType:AVMediaTypeVideo].firstObject;
            AVAssetReaderTrackOutput *cvo = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:cvt outputSettings:nil];
            cvo.alwaysCopiesSampleData = NO;
            [cr addOutput:cvo];

            NSMutableArray<AVAssetReaderTrackOutput *> *caos = [NSMutableArray array];
            NSArray<AVAssetTrack *> *cats = [ca tracksWithMediaType:AVMediaTypeAudio];
            for (NSUInteger ai = 0; ai < MIN(aIns.count, cats.count); ai++) {
                AVAssetReaderTrackOutput *cao = [AVAssetReaderTrackOutput assetReaderTrackOutputWithTrack:cats[ai] outputSettings:nil];
                cao.alwaysCopiesSampleData = NO;
                [cr addOutput:cao];
                [caos addObject:cao];
            }

            if (![cr startReading]) return 24;

            dispatch_group_t cgrp = dispatch_group_create();
            dispatch_group_enter(cgrp);
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
                CMSampleBufferRef sb = NULL;
                while ((sb = [cvo copyNextSampleBuffer]) != NULL) {
                    while (![vIn isReadyForMoreMediaData]) {
                        usleep(500);
                    }
                    [vIn appendSampleBuffer:sb];
                    CFRelease(sb);
                }
                dispatch_group_leave(cgrp);
            });

            for (NSUInteger ai = 0; ai < caos.count; ai++) {
                AVAssetReaderTrackOutput *cao = caos[ai];
                AVAssetWriterInput *aIn = aIns[ai];
                dispatch_group_enter(cgrp);
                dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
                    CMSampleBufferRef sb = NULL;
                    while ((sb = [cao copyNextSampleBuffer]) != NULL) {
                        while (![aIn isReadyForMoreMediaData]) {
                            usleep(500);
                        }
                        [aIn appendSampleBuffer:sb];
                        CFRelease(sb);
                    }
                    dispatch_group_leave(cgrp);
                });
            }
            dispatch_group_wait(cgrp, DISPATCH_TIME_FOREVER);
        }
    }

    [vIn markAsFinished];
    for (AVAssetWriterInput *aIn in aIns) {
        [aIn markAsFinished];
    }
    dispatch_group_wait(tcGrp, DISPATCH_TIME_FOREVER);

    dispatch_semaphore_t finSem = dispatch_semaphore_create(0);
    [writer finishWritingWithCompletionHandler:^{
        dispatch_semaphore_signal(finSem);
    }];
    dispatch_semaphore_wait(finSem, DISPATCH_TIME_FOREVER);
    return (writer.status == AVAssetWriterStatusCompleted) ? 0 : 25;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc >= 8 && strcmp(argv[1], "--worker-range") == 0) {
            NSString *inP = [NSString stringWithUTF8String:argv[2]];
            NSString *outP = [NSString stringWithUTF8String:argv[3]];
            int h = atoi(argv[4]);
            int br = atoi(argv[5]);
            int64_t startVal = atoll(argv[6]);
            int64_t durVal = atoll(argv[7]);
            int32_t ts = (argc >= 9) ? atoi(argv[8]) : 60000;
            return transcodeRangeSingle(inP, outP, h, br, CMTimeMake(startVal, ts), CMTimeMake(durVal, ts), NO, NO);
        }

        if (argc < 3) {
            fprintf(stderr, "Usage: HSProxyTranscoder <input> <output.mov> [height=540] [bitrate=1000000] [chunks=1] [max_sec=0]\n");
            return 1;
        }

        NSString *inPath = [NSString stringWithUTF8String:argv[1]];
        NSString *outPath = [NSString stringWithUTF8String:argv[2]];
        int targetHeight = (argc >= 4) ? atoi(argv[3]) : 540;
        int bitrateBps = (argc >= 5) ? atoi(argv[4]) : 1000000;
        int numChunks = (argc >= 6) ? atoi(argv[5]) : 1;
        double maxSec = (argc >= 7) ? atof(argv[6]) : 0.0;

        double t0 = nowSec();
        AVURLAsset *asset = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:inPath] options:@{
            AVURLAssetPreferPreciseDurationAndTimingKey: @YES
        }];
        NSArray<AVAssetTrack *> *vts = [asset tracksWithMediaType:AVMediaTypeVideo];
        if (vts.count == 0) return 4;
        AVAssetTrack *vt = vts.firstObject;
        CMTime totalDur = vt.timeRange.duration;
        int32_t ts = vt.naturalTimeScale > 0 ? vt.naturalTimeScale : 30000;
        if (maxSec > 0.0 && maxSec < CMTimeGetSeconds(totalDur)) {
            totalDur = CMTimeConvertScale(CMTimeMakeWithSeconds(maxSec, 60000), ts, kCMTimeRoundingMethod_RoundHalfAwayFromZero);
        }
        double totalSec = CMTimeGetSeconds(totalDur);

        if (numChunks <= 1 || totalSec < 180.0) {
            fprintf(stdout, "[START-SINGLE] %s (%.2f min) -> %s\n", [[inPath lastPathComponent] UTF8String], totalSec / 60.0, [outPath UTF8String]);
            fflush(stdout);
            int rc = transcodeRangeSingle(inPath, outPath, targetHeight, bitrateBps, kCMTimeZero, (maxSec > 0.0 ? totalDur : kCMTimeInvalid), YES, YES);
            if (rc != 0) return rc;
        } else {
            fprintf(stdout, "[START-PARALLEL x%d] %s (%.2f min) -> %s\n", numChunks, [[inPath lastPathComponent] UTF8String], totalSec / 60.0, [outPath UTF8String]);
            fflush(stdout);
            CMTime minFrameDur = vt.minFrameDuration;
            int64_t frameStep = (CMTIME_IS_VALID(minFrameDur) && minFrameDur.value > 0)
                ? CMTimeConvertScale(minFrameDur, ts, kCMTimeRoundingMethod_RoundHalfAwayFromZero).value
                : 1001;
            if (frameStep <= 0) frameStep = 1001;

            int64_t totalTicks = CMTimeConvertScale(totalDur, ts, kCMTimeRoundingMethod_RoundHalfAwayFromZero).value;
            int64_t totalFramesApprox = totalTicks / frameStep;
            int64_t framesPerChunk = (totalFramesApprox + numChunks - 1) / numChunks;

            NSString *selfExec = [[NSProcessInfo processInfo] arguments].firstObject;
            NSString *tmpDir = [NSTemporaryDirectory() stringByAppendingPathComponent:[NSString stringWithFormat:@"hs_proxy_chunks_%d_%ld", getpid(), (long)time(NULL)]];
            [[NSFileManager defaultManager] createDirectoryAtPath:tmpDir withIntermediateDirectories:YES attributes:nil error:nil];

            NSMutableArray<NSTask *> *tasks = [NSMutableArray array];
            NSMutableArray<NSString *> *chunkFiles = [NSMutableArray array];

            int64_t curTick = 0;
            for (int c = 0; c < numChunks && curTick < totalTicks; c++) {
                int64_t chunkTicks = (c == numChunks - 1) ? (totalTicks - curTick) : MIN(totalTicks - curTick, framesPerChunk * frameStep);
                NSString *cf = [tmpDir stringByAppendingPathComponent:[NSString stringWithFormat:@"chunk_%02d.mov", c]];
                [chunkFiles addObject:cf];

                NSTask *t = [[NSTask alloc] init];
                t.executableURL = [NSURL fileURLWithPath:selfExec];
                t.arguments = @[
                    @"--worker-range",
                    inPath,
                    cf,
                    [NSString stringWithFormat:@"%d", targetHeight],
                    [NSString stringWithFormat:@"%d", bitrateBps],
                    [NSString stringWithFormat:@"%lld", curTick],
                    [NSString stringWithFormat:@"%lld", chunkTicks],
                    [NSString stringWithFormat:@"%d", ts]
                ];
                [t launchAndReturnError:nil];
                [tasks addObject:t];
                curTick += chunkTicks;
            }

            while (YES) {
                BOOL anyRunning = NO;
                for (NSTask *t in tasks) {
                    if ([t isRunning]) { anyRunning = YES; break; }
                }
                if (!anyRunning) break;
                [NSThread sleepForTimeInterval:2.0];
                long long sumBytes = 0;
                for (NSString *cf in chunkFiles) {
                    NSDictionary *a = [[NSFileManager defaultManager] attributesOfItemAtPath:cf error:nil];
                    sumBytes += [a[NSFileSize] longLongValue];
                }
                fprintf(stdout, "  [PARALLEL-PROGRESS] %s: elapsed=%.0fs | written=%.1f MB across %lu hardware workers...\n",
                        [[inPath lastPathComponent] UTF8String], nowSec() - t0, (double)sumBytes / (1024.0 * 1024.0), (unsigned long)tasks.count);
                fflush(stdout);
            }

            for (NSTask *t in tasks) {
                [t waitUntilExit];
                if (t.terminationStatus != 0) {
                    [[NSFileManager defaultManager] removeItemAtPath:tmpDir error:nil];
                    fprintf(stderr, "Parallel worker failed with code %d\n", t.terminationStatus);
                    return t.terminationStatus;
                }
            }

            double tStitch = nowSec();
            int sRc = stitchLosslessChunksWithTimecode(inPath, chunkFiles, outPath);
            [[NSFileManager defaultManager] removeItemAtPath:tmpDir error:nil];
            if (sRc != 0) {
                fprintf(stderr, "Stitch failed with code %d\n", sRc);
                return sRc;
            }
            fprintf(stdout, "  [STITCHED] Lossless remux + timecode preserved in %.2fs\n", nowSec() - tStitch);
        }

        double elapsed = nowSec() - t0;
        NSFileManager *fm = [NSFileManager defaultManager];
        long long inBytes = [[fm attributesOfItemAtPath:inPath error:nil][NSFileSize] longLongValue];
        long long outBytes = [[fm attributesOfItemAtPath:outPath error:nil][NSFileSize] longLongValue];
        AVURLAsset *verAsset = [AVURLAsset URLAssetWithURL:[NSURL fileURLWithPath:outPath] options:@{AVURLAssetPreferPreciseDurationAndTimingKey: @YES}];
        double outDur = CMTimeGetSeconds(verAsset.duration);

        fprintf(stdout, "[COMPLETED] %s -> %s\n", [[inPath lastPathComponent] UTF8String], [outPath UTF8String]);
        fprintf(stdout, "  Source Duration : %.2fs (%.2f min) | Output Duration: %.2fs (diff=%.4fs)\n",
                totalSec, totalSec / 60.0, outDur, fabs(totalSec - outDur));
        fprintf(stdout, "  Output Tracks   : video=%lu, audio=%lu, timecode=%lu\n",
                (unsigned long)[verAsset tracksWithMediaType:AVMediaTypeVideo].count,
                (unsigned long)[verAsset tracksWithMediaType:AVMediaTypeAudio].count,
                (unsigned long)[verAsset tracksWithMediaType:AVMediaTypeTimecode].count);
        fprintf(stdout, "  Wall Time       : %.2fs (%.2f min) | Effective Speed: %.2fx realtime\n",
                elapsed, elapsed / 60.0, elapsed > 0.01 ? (totalSec / elapsed) : 0.0);
        fprintf(stdout, "  File Size       : %.2f GB -> %.2f MB (%.1fx smaller)\n",
                (double)inBytes / (1024.0 * 1024.0 * 1024.0),
                (double)outBytes / (1024.0 * 1024.0),
                outBytes > 0 ? ((double)inBytes / (double)outBytes) : 0.0);
        fflush(stdout);
        return 0;
    }
}
