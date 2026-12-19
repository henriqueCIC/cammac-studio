import Foundation
import AVFoundation
import CoreImage
import Metal
import Vision

// Uso:
//   m1_stabilize <input> <output_mp4> [start_s] [duration_s] [smooth_passes] [rx] [ry] [hdr_boost] [overscan]
//   m1_stabilize --v2-gpu    <input> <output_mp4> [start_s] [duration_s] [smooth_passes] [rx] [ry] [hdr_boost] [max_roll_deg]
//   m1_stabilize --track-cmd <input> <out_cmd_txt> [start_s] [duration_s] [smooth_passes] [rx] [ry]
//   m1_stabilize --track-v2  <input> <out_cmd_txt> [start_s] [duration_s] [smooth_passes] [rx] [ry] [max_roll_deg]
let rawArgs = CommandLine.arguments
let flag = rawArgs.count >= 2 ? rawArgs[1] : ""
let trackOnlyMode = flag == "--track-cmd"
let trackV2Mode = flag == "--track-v2"
let renderV2Gpu = flag == "--v2-gpu"
let useHomography = trackV2Mode || renderV2Gpu
let args: [String] = (trackOnlyMode || trackV2Mode || renderV2Gpu) ? ([rawArgs[0]] + Array(rawArgs.dropFirst(2))) : rawArgs
guard args.count >= 3 else {
    fputs("Uso: m1_stabilize [--v2-gpu|--track-cmd|--track-v2] <input> <output> [start_s] [duration_s] [smooth_passes] [rx] [ry]\n", stderr)
    exit(2)
}

let inPath = args[1]
let outPath = args[2]
let startSec = args.count > 3 ? (Double(args[3]) ?? 0.0) : 0.0
let durationSec = args.count > 4 ? (Double(args[4]) ?? 0.0) : 0.0
let smoothPasses = max(1, min(40, args.count > 5 ? (Int(args[5]) ?? 20) : 20))
let maxShiftX = max(0.0, min(64.0, args.count > 6 ? (Double(args[6]) ?? 32.0) : 32.0))
let maxShiftY = max(0.0, min(64.0, args.count > 7 ? (Double(args[7]) ?? 32.0) : 32.0))
let hdrBoost = (args.count > 8 ? (Int(args[8]) ?? 1) : 1) != 0
let overscan = max(1.0, min(1.08, args.count > 9 ? (Double(args[9]) ?? 1.0) : 1.0))
let maxRollDeg = max(0.5, min(12.0, args.count > 8 ? (Double(args[8]) ?? 4.5) : 4.5))
let rollParamArg = max(0.5, min(12.0, args.count > 9 ? (Double(args[9]) ?? 4.5) : 4.5))
let effMaxRollDeg = renderV2Gpu ? rollParamArg : maxRollDeg

let inURL = URL(fileURLWithPath: inPath)
let asset = AVURLAsset(url: inURL)
guard let track = asset.tracks(withMediaType: .video).first else {
    fputs("Erro: nenhuma faixa de video encontrada\n", stderr)
    exit(1)
}

let totalDur = CMTimeGetSeconds(asset.duration)
let effStart = max(0.0, startSec)
let effDur = durationSec > 0.0 ? min(durationSec, max(0.05, totalDur - effStart)) : max(0.05, totalDur - effStart)
let fps = max(1.0, Double(track.nominalFrameRate))
let frameDur = CMTime(value: 1, timescale: CMTimeScale(round(fps)))
let targetFrames = durationSec > 0.0 ? max(1, Int(round(effDur * fps))) : Int.max

let size = track.naturalSize.applying(track.preferredTransform)
let w = Int(abs(size.width))
let h = Int(abs(size.height))

guard let mtlDevice = MTLCreateSystemDefaultDevice() else {
    fputs("Erro: Metal GPU nao disponivel\n", stderr)
    exit(1)
}
let ciCtx = CIContext(mtlDevice: mtlDevice, options: [
    .cacheIntermediates: false,
    .workingColorSpace: NSNull()
])

let doStab = (maxShiftX >= 1.0 && maxShiftY >= 1.0)
var compX: [Double] = []
var compY: [Double] = []
var compRoll: [Double] = []
var smoothZoom: [Double] = []

if doStab {
    let roiRect = CGRect(
        x: Double(w) * 0.16,
        y: Double(h) * 0.28,
        width: Double(w) * 0.68,
        height: Double(h) * 0.62
    )

    let reader1 = try AVAssetReader(asset: asset)
    reader1.timeRange = CMTimeRange(
        start: CMTime(seconds: effStart, preferredTimescale: 600),
        duration: CMTime(seconds: effDur, preferredTimescale: 600)
    )
    let rOut1 = AVAssetReaderTrackOutput(track: track, outputSettings: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferMetalCompatibilityKey as String: true
    ])
    rOut1.alwaysCopiesSampleData = false
    reader1.add(rOut1)
    guard reader1.startReading() else {
        fputs("Erro ao iniciar leitura 1: \(reader1.error?.localizedDescription ?? "desconhecido")\n", stderr)
        exit(1)
    }

    var deltasX: [Double] = []
    var deltasY: [Double] = []
    var deltasRoll: [Double] = []
    var prevCrop: CIImage? = nil
    var prevCG: CGImage? = nil
    let seqHandler = VNSequenceRequestHandler()
    let regScale: Double = 0.25
    let scaleTf = CGAffineTransform(scaleX: regScale, y: regScale)
    let originShiftTf = CGAffineTransform(translationX: -roiRect.minX, y: -roiRect.minY)
    let cgCropRect = CGRect(x: 0, y: 0, width: roiRect.width * regScale, height: roiRect.height * regScale)
    let rcx = Float((Double(w) * 0.5 - roiRect.minX) * regScale)
    let rcy = Float((Double(h) * 0.5 - roiRect.minY) * regScale)
    let maxRollRad = effMaxRollDeg * Double.pi / 180.0

    while deltasX.count < targetFrames, let sbuf = rOut1.copyNextSampleBuffer() {
        guard let pb = CMSampleBufferGetImageBuffer(sbuf) else { continue }
        let baseCrop = CIImage(cvPixelBuffer: pb, options: [.colorSpace: NSNull()]).cropped(to: roiRect)
        let curCrop = baseCrop.transformed(by: originShiftTf).transformed(by: scaleTf)
        var dx = 0.0
        var dy = 0.0
        var dRoll = 0.0
        if useHomography {
            if let curCG = ciCtx.createCGImage(curCrop, from: cgCropRect) {
                if let pCG = prevCG {
                    let req = VNHomographicImageRegistrationRequest(targetedCGImage: curCG, orientation: .up)
                    try? seqHandler.perform([req], on: pCG, orientation: .up)
                    if let obs = req.results?.first as? VNImageHomographicAlignmentObservation {
                        let mInv = simd_inverse(obs.warpTransform)
                        let pOut = simd_mul(mInv, SIMD3<Float>(rcx, rcy, 1.0))
                        if pOut.z.isFinite && abs(pOut.z) > 1e-4 {
                            let tx = Double(pOut.x / pOut.z - rcx) / regScale
                            let ty = Double(pOut.y / pOut.z - rcy) / regScale
                            let rRad = atan2(Double(mInv.columns.0.y), Double(mInv.columns.0.x))
                            if tx.isFinite && abs(tx) <= maxShiftX * 1.5 { dx = tx }
                            if ty.isFinite && abs(ty) <= maxShiftY * 1.5 { dy = ty }
                            if rRad.isFinite && abs(rRad) <= maxRollRad * 1.5 { dRoll = rRad }
                        }
                    }
                }
                prevCG = curCG
            }
        } else {
            if let p = prevCrop {
                let req = VNTranslationalImageRegistrationRequest(targetedCIImage: curCrop)
                try? seqHandler.perform([req], on: p)
                if let obs = req.results?.first as? VNImageTranslationAlignmentObservation {
                    let tx = Double(obs.alignmentTransform.tx) / regScale
                    let ty = Double(obs.alignmentTransform.ty) / regScale
                    if tx.isFinite && abs(tx) <= maxShiftX * 1.5 { dx = tx }
                    if ty.isFinite && abs(ty) <= maxShiftY * 1.5 { dy = ty }
                }
            }
            prevCrop = curCrop
        }
        deltasX.append(dx)
        deltasY.append(dy)
        deltasRoll.append(dRoll)
    }

    let nFrames = deltasX.count
    guard nFrames > 0 else {
        fputs("Erro: zero frames lidos no intervalo\n", stderr)
        exit(1)
    }

    var rawX = [Double](repeating: 0.0, count: nFrames)
    var rawY = [Double](repeating: 0.0, count: nFrames)
    var rawRoll = [Double](repeating: 0.0, count: nFrames)
    let leak = 0.94
    let leakRoll = 0.90
    for i in 1..<nFrames {
        rawX[i] = rawX[i - 1] * leak + deltasX[i]
        rawY[i] = rawY[i - 1] * leak + deltasY[i]
        rawRoll[i] = rawRoll[i - 1] * leakRoll + deltasRoll[i]
    }

    var smoothX = rawX
    var smoothY = rawY
    var smoothRoll = rawRoll
    for _ in 0..<smoothPasses {
        var tmpX = smoothX
        var tmpY = smoothY
        var tmpR = smoothRoll
        for i in 1..<(nFrames - 1) {
            tmpX[i] = 0.25 * smoothX[i - 1] + 0.50 * smoothX[i] + 0.25 * smoothX[i + 1]
            tmpY[i] = 0.25 * smoothY[i - 1] + 0.50 * smoothY[i] + 0.25 * smoothY[i + 1]
            tmpR[i] = 0.25 * smoothRoll[i - 1] + 0.50 * smoothRoll[i] + 0.25 * smoothRoll[i + 1]
        }
        smoothX = tmpX
        smoothY = tmpY
        smoothRoll = tmpR
    }

    compX = [Double](repeating: 0.0, count: nFrames)
    compY = [Double](repeating: 0.0, count: nFrames)
    compRoll = [Double](repeating: 0.0, count: nFrames)
    let edgeTaper = min(8, max(1, nFrames / 10))
    for i in 0..<nFrames {
        var taper = 1.0
        if i < edgeTaper {
            taper = Double(i) / Double(edgeTaper)
        } else if i >= nFrames - edgeTaper {
            taper = Double(nFrames - 1 - i) / Double(edgeTaper)
        }
        compX[i] = max(-maxShiftX, min(maxShiftX, (smoothX[i] - rawX[i]) * taper))
        compY[i] = max(-maxShiftY, min(maxShiftY, (smoothY[i] - rawY[i]) * taper))
        compRoll[i] = max(-maxRollRad, min(maxRollRad, (smoothRoll[i] - rawRoll[i]) * taper))
    }

    if useHomography {
        let W = Double(w)
        let H = Double(h)
        let hw = W * 0.5
        let hh = H * 0.5
        let baseCorners: [(Double, Double)] = [(-hw, -hh), (hw, -hh), (-hw, hh), (hw, hh)]

        var reqZoom = [Double](repeating: 1.0, count: nFrames)
        var maxRollAbs = 0.0
        for i in 0..<nFrames {
            let th = compRoll[i]
            maxRollAbs = max(maxRollAbs, abs(th) * 180.0 / Double.pi)
            let c = cos(th), s = sin(th)
            let cxOff = compX[i], cyOff = compY[i]
            var zNeed = 1.0
            for (ux, uy) in baseCorners {
                let rx0 = ux * c - uy * s
                let ry0 = ux * s + uy * c
                if rx0 > 0 {
                    zNeed = max(zNeed, rx0 / max(1.0, hw + cxOff))
                } else if rx0 < 0 {
                    zNeed = max(zNeed, (-rx0) / max(1.0, hw - cxOff))
                }
                if ry0 > 0 {
                    zNeed = max(zNeed, ry0 / max(1.0, hh - cyOff))
                } else if ry0 < 0 {
                    zNeed = max(zNeed, (-ry0) / max(1.0, hh + cyOff))
                }
            }
            reqZoom[i] = min(1.14, max(1.0, zNeed))
        }

        var peakZoom = reqZoom
        let win = 10
        for i in 0..<nFrames {
            var mx = reqZoom[i]
            let lo = max(0, i - win), hi = min(nFrames - 1, i + win)
            for j in lo...hi {
                if reqZoom[j] > mx { mx = reqZoom[j] }
            }
            peakZoom[i] = mx
        }
        smoothZoom = peakZoom
        for i in 1..<nFrames {
            let prevZ = smoothZoom[i - 1]
            let target = peakZoom[i]
            let alpha = target > prevZ ? 0.35 : 0.04
            smoothZoom[i] = max(reqZoom[i], prevZ + (target - prevZ) * alpha)
        }

        if trackV2Mode {
            var lines = [String]()
            lines.reserveCapacity(nFrames)
            var sumZoom = 0.0
            var maxZoomSeen = 1.0
            for i in 0..<nFrames {
                let t = Double(i) / fps
                let z = smoothZoom[i]
                sumZoom += z
                if z > maxZoomSeen { maxZoomSeen = z }
                let invZ = 1.0 / z
                let th = compRoll[i]
                let c = cos(th), s = sin(th)
                var coords = [Double]()
                coords.reserveCapacity(8)
                for (ux, uy) in baseCorners {
                    let sx = ux * invZ
                    let sy = uy * invZ
                    let rx = sx * c - sy * s
                    let ry = sx * s + sy * c
                    let px = max(0.0, min(W, hw + rx - compX[i]))
                    let py = max(0.0, min(H, hh + ry + compY[i]))
                    coords.append(px)
                    coords.append(py)
                }
                lines.append(String(
                    format: "%.6f perspective x0 %.2f, perspective y0 %.2f, perspective x1 %.2f, perspective y1 %.2f, perspective x2 %.2f, perspective y2 %.2f, perspective x3 %.2f, perspective y3 %.2f;",
                    t, coords[0], coords[1], coords[2], coords[3], coords[4], coords[5], coords[6], coords[7]
                ))
            }
            try lines.joined(separator: "\n").write(toFile: outPath, atomically: true, encoding: .utf8)
            let avgZ = sumZoom / Double(nFrames)
            print(String(format: "OK_TRACK_V2 frames=%d smooth=%d avg_zoom=%.4f max_zoom=%.4f max_roll_deg=%.2f", nFrames, smoothPasses, avgZ, maxZoomSeen, maxRollAbs))
            exit(0)
        }
    }
}

if trackOnlyMode {
    let pad = Int(ceil(max(maxShiftX, maxShiftY)))
    var lines = [String]()
    lines.reserveCapacity(compX.count)
    for i in 0..<compX.count {
        let t = Double(i) / fps
        // Vision/CIImage Y aponta para cima; ffmpeg crop Y aponta para baixo.
        // Para deslocar o frame +compX/+compY, a janela de crop anda -compX/+compY.
        let cx = max(0, min(pad * 2, pad - Int(round(compX[i]))))
        let cy = max(0, min(pad * 2, pad + Int(round(compY[i]))))
        lines.append(String(format: "%.6f crop x %d, crop y %d;", t, cx, cy))
    }
    try lines.joined(separator: "\n").write(toFile: outPath, atomically: true, encoding: .utf8)
    print("OK_TRACK frames=\(compX.count) pad=\(pad) smooth=\(smoothPasses)")
    exit(0)
}

let reader2 = try AVAssetReader(asset: asset)
reader2.timeRange = CMTimeRange(
    start: CMTime(seconds: effStart, preferredTimescale: 600),
    duration: CMTime(seconds: effDur, preferredTimescale: 600)
)
let rOut2 = AVAssetReaderTrackOutput(track: track, outputSettings: [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
    kCVPixelBufferMetalCompatibilityKey as String: true
])
rOut2.alwaysCopiesSampleData = false
reader2.add(rOut2)
guard reader2.startReading() else {
    fputs("Erro ao iniciar leitura 2: \(reader2.error?.localizedDescription ?? "desconhecido")\n", stderr)
    exit(1)
}

let outURL = URL(fileURLWithPath: outPath)
try? FileManager.default.removeItem(at: outURL)
let writer = try AVAssetWriter(outputURL: outURL, fileType: .mp4)
let wIn = AVAssetWriterInput(mediaType: .video, outputSettings: [
    AVVideoCodecKey: AVVideoCodecType.h264,
    AVVideoWidthKey: w,
    AVVideoHeightKey: h,
    AVVideoCompressionPropertiesKey: [
        AVVideoAverageBitRateKey: 24_000_000,
        AVVideoExpectedSourceFrameRateKey: Int(round(fps)),
        AVVideoMaxKeyFrameIntervalKey: Int(round(fps)),
        AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel
    ]
])
let adaptor = AVAssetWriterInputPixelBufferAdaptor(
    assetWriterInput: wIn,
    sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferMetalCompatibilityKey as String: true
    ]
)
writer.add(wIn)
writer.startWriting()
writer.startSession(atSourceTime: .zero)

let fullRect = CGRect(x: 0, y: 0, width: w, height: h)
let cx = Double(w) * 0.5
let cy = Double(h) * 0.5
var idx = 0

while idx < targetFrames, let sbuf = rOut2.copyNextSampleBuffer() {
    if doStab && idx >= compX.count { break }
    guard let pb = CMSampleBufferGetImageBuffer(sbuf) else { continue }
    var img = CIImage(cvPixelBuffer: pb, options: [.colorSpace: NSNull()])

    if doStab {
        let sx = compX[idx]
        let sy = compY[idx]
        var tf = CGAffineTransform.identity
        if renderV2Gpu && idx < compRoll.count && idx < smoothZoom.count {
            let z = smoothZoom[idx]
            let roll = compRoll[idx]
            tf = CGAffineTransform(translationX: cx + sx, y: cy + sy)
                .rotated(by: roll)
                .scaledBy(x: z, y: z)
                .translatedBy(x: -cx, y: -cy)
        } else if overscan > 1.001 {
            tf = tf.translatedBy(x: cx, y: cy)
                .scaledBy(x: overscan, y: overscan)
                .translatedBy(x: -cx + sx, y: -cy + sy)
        } else {
            tf = tf.translatedBy(x: sx, y: sy)
        }
        img = img.clampedToExtent().transformed(by: tf).cropped(to: fullRect)
    }

    if hdrBoost {
        if let hs = CIFilter(name: "CIHighlightShadowAdjust") {
            hs.setValue(img, forKey: kCIInputImageKey)
            hs.setValue(0.88, forKey: "inputHighlightAmount")
            hs.setValue(0.0, forKey: "inputShadowAmount")
            hs.setValue(3.0, forKey: "inputRadius")
            if let o = hs.outputImage { img = o }
        }
        if let vib = CIFilter(name: "CIVibrance") {
            vib.setValue(img, forKey: kCIInputImageKey)
            vib.setValue(0.06, forKey: "inputAmount")
            if let o = vib.outputImage { img = o }
        }
        img = img.cropped(to: fullRect)
    }

    while !wIn.isReadyForMoreMediaData { Thread.sleep(forTimeInterval: 0.001) }
    var outPB: CVPixelBuffer?
    CVPixelBufferPoolCreatePixelBuffer(nil, adaptor.pixelBufferPool!, &outPB)
    if let dstPB = outPB {
        ciCtx.render(img, to: dstPB, bounds: fullRect, colorSpace: nil)
        let pts = CMTimeMultiply(frameDur, multiplier: Int32(idx))
        adaptor.append(dstPB, withPresentationTime: pts)
    }
    idx += 1
}

wIn.markAsFinished()
let sem = DispatchSemaphore(value: 0)
writer.finishWriting { sem.signal() }
sem.wait()

if writer.status != .completed {
    fputs("Erro ao gravar MP4: \(writer.error?.localizedDescription ?? "desconhecido")\n", stderr)
    exit(1)
}
print("OK frames=\(idx) stab=\(doStab ? 1 : 0) hdr=\(hdrBoost ? 1 : 0) smooth=\(smoothPasses)")
