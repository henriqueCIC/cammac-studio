import Foundation
import AVFoundation
import CoreImage
import Metal
import Vision

// Uso:
//   m1_stabilize --thermal-status
//   m1_stabilize <input> <output_mp4> [start_s] [duration_s] [smooth_passes] [rx] [ry] [hdr_boost] [overscan]
//   m1_stabilize --v2-gpu    <input> <output_mp4> [start_s] [duration_s] [smooth_passes] [rx] [ry] [hdr_boost] [max_roll_deg] [--filters <json>]
//   m1_stabilize --track-cmd <input> <out_cmd_txt> [start_s] [duration_s] [smooth_passes] [rx] [ry]
//   m1_stabilize --track-v2  <input> <out_cmd_txt> [start_s] [duration_s] [smooth_passes] [rx] [ry] [max_roll_deg]

struct StudioFilterConfig: Codable {
    var iso_gain: Double?
    var contrast: Double?
    var gamma: Double?
    var saturation: Double?
    var temp: Double?
    var sharpness: Double?
    var denoise: Double?
    var qual_passes: Int?
    var gpu_hdr: Bool?
    var sky_recovery: Double?
    var lens_linear: Bool?
    var watermark: String?
    var bitrate_mbps: Double?
}

final class ThermalGuard {
    private let lock = NSLock()
    private var currentState: ProcessInfo.ThermalState
    private var peakLevel: Int
    private var observer: NSObjectProtocol?

    init() {
        // Documentacao Apple exige ler thermalState ao menos uma vez antes de observar notificacoes
        let initial = ProcessInfo.processInfo.thermalState
        self.currentState = initial
        self.peakLevel = ThermalGuard.level(initial)
        self.observer = NotificationCenter.default.addObserver(
            forName: ProcessInfo.thermalStateDidChangeNotification,
            object: nil,
            queue: nil
        ) { [weak self] _ in
            guard let self = self else { return }
            let st = ProcessInfo.processInfo.thermalState
            self.lock.lock()
            self.currentState = st
            self.peakLevel = max(self.peakLevel, ThermalGuard.level(st))
            self.lock.unlock()
        }
    }

    deinit {
        if let obs = observer {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    static func level(_ st: ProcessInfo.ThermalState) -> Int {
        switch st {
        case .nominal: return 0
        case .fair: return 1
        case .serious: return 2
        case .critical: return 3
        @unknown default: return 1
        }
    }

    static func name(_ st: ProcessInfo.ThermalState) -> String {
        switch st {
        case .nominal: return "nominal"
        case .fair: return "fair"
        case .serious: return "serious"
        case .critical: return "critical"
        @unknown default: return "fair"
        }
    }

    func snapshot() -> (state: ProcessInfo.ThermalState, peak: Int) {
        let live = ProcessInfo.processInfo.thermalState
        lock.lock()
        currentState = live
        peakLevel = max(peakLevel, ThermalGuard.level(live))
        let out = (currentState, peakLevel)
        lock.unlock()
        return out
    }

    /// Teto operacional = .fair (nivel 1). Em .fair modula levemente; acima disso segura ate resfriar.
    func throttleIfNeeded() {
        let (st, _) = snapshot()
        switch st {
        case .nominal:
            return
        case .fair:
            Thread.sleep(forTimeInterval: 0.002)
        case .serious:
            Thread.sleep(forTimeInterval: 0.050)
        case .critical:
            Thread.sleep(forTimeInterval: 0.150)
        @unknown default:
            Thread.sleep(forTimeInterval: 0.002)
        }
    }
}

final class BoundedSlotQueue<T> {
    private var items: [T] = []
    private var closed = false
    private let cond = NSCondition()
    private let capacity: Int

    init(capacity: Int = 2) {
        self.capacity = max(1, capacity)
    }

    func push(_ item: T) {
        cond.lock()
        while items.count >= capacity && !closed {
            cond.wait()
        }
        if !closed {
            items.append(item)
            cond.signal()
        }
        cond.unlock()
    }

    func pop() -> T? {
        cond.lock()
        while items.isEmpty && !closed {
            cond.wait()
        }
        let val = items.isEmpty ? nil : items.removeFirst()
        cond.signal()
        cond.unlock()
        return val
    }

    func close() {
        cond.lock()
        closed = true
        cond.broadcast()
        cond.unlock()
    }
}

let rawArgs = CommandLine.arguments
if rawArgs.count >= 2 && rawArgs[1] == "--thermal-status" {
    let st = ProcessInfo.processInfo.thermalState
    var lowPower = false
    if #available(macOS 12.0, *) {
        lowPower = ProcessInfo.processInfo.isLowPowerModeEnabled
    }
    print(String(
        format: "{\"state\":\"%@\",\"level\":%d,\"ceiling\":\"fair\",\"low_power\":%@}",
        ThermalGuard.name(st),
        ThermalGuard.level(st),
        lowPower ? "true" : "false"
    ))
    exit(0)
}

var filtersPath: String? = nil
var cleanedArgs: [String] = []
var argIdx = 0
while argIdx < rawArgs.count {
    if rawArgs[argIdx] == "--filters" && argIdx + 1 < rawArgs.count {
        filtersPath = rawArgs[argIdx + 1]
        argIdx += 2
        continue
    }
    cleanedArgs.append(rawArgs[argIdx])
    argIdx += 1
}

let flag = cleanedArgs.count >= 2 ? cleanedArgs[1] : ""
let trackOnlyMode = flag == "--track-cmd"
let trackV2Mode = flag == "--track-v2"
let renderV2Gpu = flag == "--v2-gpu"
let useHomography = trackV2Mode || renderV2Gpu
let args: [String] = (trackOnlyMode || trackV2Mode || renderV2Gpu)
    ? ([cleanedArgs[0]] + Array(cleanedArgs.dropFirst(2)))
    : cleanedArgs

guard args.count >= 3 else {
    fputs("Uso: m1_stabilize [--v2-gpu|--track-cmd|--track-v2|--thermal-status] <input> <output> [start_s] [duration_s] [smooth_passes] [rx] [ry]\n", stderr)
    exit(2)
}

let inPath = args[1]
let outPath = args[2]
let startSec = args.count > 3 ? (Double(args[3]) ?? 0.0) : 0.0
let durationSec = args.count > 4 ? (Double(args[4]) ?? 0.0) : 0.0
let smoothPasses = max(1, min(40, args.count > 5 ? (Int(args[5]) ?? 20) : 20))
let maxShiftX = max(0.0, min(96.0, args.count > 6 ? (Double(args[6]) ?? 32.0) : 32.0))
let maxShiftY = max(0.0, min(96.0, args.count > 7 ? (Double(args[7]) ?? 32.0) : 32.0))
let hdrBoostArg = (args.count > 8 ? (Int(args[8]) ?? 1) : 1) != 0
let overscan = max(1.0, min(1.08, args.count > 9 ? (Double(args[9]) ?? 1.0) : 1.0))
let maxRollDeg = max(0.5, min(12.0, args.count > 8 ? (Double(args[8]) ?? 4.5) : 4.5))
let rollParamArg = max(0.5, min(12.0, args.count > 9 ? (Double(args[9]) ?? 4.5) : 4.5))
let effMaxRollDeg = renderV2Gpu ? rollParamArg : maxRollDeg

var filterCfg: StudioFilterConfig? = nil
if let fPath = filtersPath, let data = try? Data(contentsOf: URL(fileURLWithPath: fPath)) {
    filterCfg = try? JSONDecoder().decode(StudioFilterConfig.self, from: data)
}

let hdrBoost = filterCfg?.gpu_hdr ?? hdrBoostArg
let useLensLinear = useHomography && (filterCfg?.lens_linear ?? true)
let targetBitrateMbps = max(6.0, min(35.0, filterCfg?.bitrate_mbps ?? (filterCfg != nil ? 18.0 : 24.0)))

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
let thermalGuard = ThermalGuard()

let doStab = (maxShiftX >= 1.0 && maxShiftY >= 1.0)
var compX: [Double] = []
var compY: [Double] = []
var compRoll: [Double] = []
var smoothZoom: [Double] = []
var rawLuma: [Double] = []
var smoothLuma: [Double] = []
var skySumR = 0.0
var skySumG = 0.0
var skySumB = 0.0
var skySamples = 0
var clipSkyR = 0.36
var clipSkyG = 0.62
var clipSkyB = 0.88
var hasRealSkyBlue = false

let fullRectGlobal = CGRect(x: 0, y: 0, width: w, height: h)
let linearKernel: CIWarpKernel? = {
    guard useLensLinear else { return nil }
    let src = """
    kernel vec2 radialUndistort(float cx, float cy, float invR, float k1, float zoom) {
        vec2 dc = destCoord() - vec2(cx, cy);
        vec2 nd = (dc / zoom) * invR;
        float r2 = dot(nd, nd);
        float factor = 1.0 + k1 * r2;
        return vec2(cx, cy) + (dc / zoom) * factor;
    }
    """
    return CIWarpKernel(source: src)
}()
let linearK1: Float = -0.12
let linearZoom: Float = {
    let cx = Double(w) * 0.5, cy = Double(h) * 0.5
    let rEdgeY = cy / sqrt(cx * cx + cy * cy)
    var z: Double = 0.975
    for _ in 0..<8 {
        let f = 1.0 + Double(linearK1) * (rEdgeY / z) * (rEdgeY / z)
        z = f / 0.994
    }
    return Float(max(0.88, min(1.05, z)))
}()
let linearInvR = Float(1.0 / sqrt(Double(w) * Double(w) * 0.25 + Double(h) * Double(h) * 0.25))

func applyLinearLensIfNeeded(_ input: CIImage) -> CIImage {
    guard let k = linearKernel else { return input }
    let fCx = Float(w) * 0.5, fCy = Float(h) * 0.5
    return k.apply(
        extent: fullRectGlobal,
        roiCallback: { _, _ in fullRectGlobal },
        image: input.clampedToExtent(),
        arguments: [fCx, fCy, linearInvR, linearK1, linearZoom]
    )?.cropped(to: fullRectGlobal) ?? input
}

func gaussianSmooth1D(_ src: [Double], sigma: Double) -> [Double] {
    let n = src.count
    if n <= 2 || sigma < 0.6 { return src }
    let radius = max(2, min(n - 1, Int(ceil(sigma * 2.2))))
    var weights = [Double](repeating: 0.0, count: radius * 2 + 1)
    var wSum = 0.0
    for k in -radius...radius {
        let wt = exp(-0.5 * Double(k * k) / (sigma * sigma))
        weights[k + radius] = wt
        wSum += wt
    }
    for i in 0..<weights.count { weights[i] /= wSum }
    var dst = [Double](repeating: 0.0, count: n)
    for i in 0..<n {
        var acc = 0.0
        for k in -radius...radius {
            var j = i + k
            if j < 0 { j = -j }
            if j >= n { j = 2 * n - 2 - j }
            j = max(0, min(n - 1, j))
            acc += src[j] * weights[k + radius]
        }
        dst[i] = acc
    }
    return dst
}

func sampleCGMeanLumaAndSky(_ cg: CGImage) -> Double {
    guard let prov = cg.dataProvider, let data = prov.data,
          let ptr = CFDataGetBytePtr(data) else { return 0.5 }
    let len = CFDataGetLength(data)
    let cw = cg.width
    let ch = cg.height
    let bpr = cg.bytesPerRow
    let isLittle = (cg.bitmapInfo.rawValue & CGBitmapInfo.byteOrderMask.rawValue) == CGBitmapInfo.byteOrder32Little.rawValue

    let stepY = max(1, ch / 12)
    let stepX = max(1, cw / 16)
    var sum = 0.0
    var cnt = 0
    let skyMaxRow = Int(Double(ch) * 0.42)
    var y = 0
    while y < ch {
        let rowBase = y * bpr
        var x = 0
        while x < cw {
            let p = rowBase + x * 4
            if p + 3 < len {
                let r = Double(isLittle ? ptr[p + 2] : ptr[p])
                let g = Double(ptr[p + 1])
                let b = Double(isLittle ? ptr[p] : ptr[p + 2])
                sum += (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
                cnt += 1
                // Coleta azul real de ceu nos ~42% superiores (ignora branco lavado e cores quentes de predios)
                if y < skyMaxRow && b > r + 14.0 && b > 75.0 && b < 244.0 && g >= r - 4.0 {
                    skySumR += r / 255.0
                    skySumG += g / 255.0
                    skySumB += b / 255.0
                    skySamples += 1
                }
            }
            x += stepX
        }
        y += stepY
    }
    return cnt > 0 ? max(0.05, sum / Double(cnt)) : 0.5
}

if doStab {
    let roiRect = useHomography
        ? CGRect(x: Double(w) * 0.16, y: Double(h) * 0.26, width: Double(w) * 0.68, height: Double(h) * 0.62)
        : CGRect(x: Double(w) * 0.16, y: Double(h) * 0.28, width: Double(w) * 0.68, height: Double(h) * 0.62)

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
    var isOutlier: [Bool] = []
    let regScale: Double = 0.25
    let scaleTf = CGAffineTransform(scaleX: regScale, y: regScale)
    let originShiftTf = CGAffineTransform(translationX: -roiRect.minX, y: -roiRect.minY)
    let cgCropRect = CGRect(x: 0, y: 0, width: roiRect.width * regScale, height: roiRect.height * regScale)
    let rcx = Float((Double(w) * 0.5 - roiRect.minX) * regScale)
    let rcy = Float((Double(h) * 0.5 - roiRect.minY) * regScale)
    let maxRollRad = effMaxRollDeg * Double.pi / 180.0
    let maxPerFrameRollRad = 1.8 * Double.pi / 180.0
    let seqHandler = VNSequenceRequestHandler()

    if useHomography {
        struct TrackSample {
            let main: CGImage
            let luma: Double
        }
        let trackQueue = BoundedSlotQueue<TrackSample>(capacity: 2)
        let decThread = DispatchQueue(label: "cammac.v2.track.decoder", qos: .userInitiated)
        decThread.async {
            var count = 0
            while count < targetFrames {
                var produced = false
                autoreleasepool {
                    if let sbuf = rOut1.copyNextSampleBuffer(),
                       let pb = CMSampleBufferGetImageBuffer(sbuf) {
                        let baseCrop = CIImage(cvPixelBuffer: pb, options: [.colorSpace: NSNull()]).cropped(to: roiRect)
                        let curCrop = baseCrop.transformed(by: originShiftTf).transformed(by: scaleTf)
                        if let curCG = ciCtx.createCGImage(curCrop, from: cgCropRect) {
                            let lm = sampleCGMeanLumaAndSky(curCG)
                            trackQueue.push(TrackSample(main: curCG, luma: lm))
                            count += 1
                        }
                        produced = true
                    }
                }
                if !produced { break }
            }
            trackQueue.close()
        }

        var prevSample: TrackSample? = nil
        var fIdx = 0
        while let smp = trackQueue.pop() {
            var dx = 0.0
            var dy = 0.0
            var dRoll = 0.0
            var outlier = false
            rawLuma.append(smp.luma)
            if let pSmp = prevSample {
                autoreleasepool {
                    let req = VNHomographicImageRegistrationRequest(targetedCGImage: smp.main, orientation: .up)
                    try? seqHandler.perform([req], on: pSmp.main, orientation: .up)
                    if let obs = req.results?.first as? VNImageHomographicAlignmentObservation {
                        let mInv = simd_inverse(obs.warpTransform)
                        let pOut = simd_mul(mInv, SIMD3<Float>(rcx, rcy, 1.0))
                        if pOut.z.isFinite && abs(pOut.z) > 1e-4 {
                            let tx = Double(pOut.x / pOut.z - rcx) / regScale
                            let ty = Double(pOut.y / pOut.z - rcy) / regScale
                            let rRad = atan2(Double(mInv.columns.0.y), Double(mInv.columns.0.x))
                            if tx.isFinite && ty.isFinite && rRad.isFinite
                                && abs(rRad) <= maxPerFrameRollRad
                                && abs(tx) <= maxShiftX * 1.25
                                && abs(ty) <= maxShiftY * 1.25 {
                                dx = tx
                                dy = ty
                                dRoll = rRad
                            } else {
                                outlier = true
                            }
                        } else {
                            outlier = true
                        }
                    } else {
                        outlier = true
                    }
                }
            }
            deltasX.append(dx)
            deltasY.append(dy)
            deltasRoll.append(dRoll)
            isOutlier.append(outlier)
            prevSample = smp
            fIdx += 1
            if fIdx % 12 == 0 {
                thermalGuard.throttleIfNeeded()
            }
        }
        if rawLuma.count > 4 {
            smoothLuma = gaussianSmooth1D(rawLuma, sigma: 20.0)
        }
    } else {
        var prevCrop: CIImage? = nil
        while deltasX.count < targetFrames, let sbuf = rOut1.copyNextSampleBuffer() {
            guard let pb = CMSampleBufferGetImageBuffer(sbuf) else { continue }
            let baseCrop = CIImage(cvPixelBuffer: pb, options: [.colorSpace: NSNull()]).cropped(to: roiRect)
            let curCrop = baseCrop.transformed(by: originShiftTf).transformed(by: scaleTf)
            var dx = 0.0
            var dy = 0.0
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
            deltasX.append(dx)
            deltasY.append(dy)
            deltasRoll.append(0.0)
            isOutlier.append(false)
            prevCrop = curCrop
        }
    }

    let nFrames = deltasX.count
    guard nFrames > 0 else {
        fputs("Erro: zero frames lidos no intervalo\n", stderr)
        exit(1)
    }

    // Limpa outliers isolados (ex.: fios/sombras causando salto espurio num unico frame) antes de integrar
    if useHomography && nFrames >= 5 {
        for i in 1..<(nFrames - 1) where isOutlier[i] {
            if !isOutlier[i - 1] && !isOutlier[i + 1] {
                deltasX[i] = 0.5 * (deltasX[i - 1] + deltasX[i + 1])
                deltasY[i] = 0.5 * (deltasY[i - 1] + deltasY[i + 1])
                deltasRoll[i] = 0.5 * (deltasRoll[i - 1] + deltasRoll[i + 1])
            }
        }
        func median5(_ a: [Double], _ idx: Int) -> Double {
            let s = [a[idx - 2], a[idx - 1], a[idx], a[idx + 1], a[idx + 2]].sorted()
            return s[2]
        }
        let origDX = deltasX, origDY = deltasY, origDR = deltasRoll
        let spikeRollRad = 0.85 * Double.pi / 180.0
        for i in 2..<(nFrames - 2) {
            let mX = median5(origDX, i)
            let mY = median5(origDY, i)
            let mR = median5(origDR, i)
            if abs(origDX[i] - mX) > 14.0 && abs(origDX[i - 1] - mX) < 8.0 && abs(origDX[i + 1] - mX) < 8.0 {
                deltasX[i] = mX
            }
            if abs(origDY[i] - mY) > 14.0 && abs(origDY[i - 1] - mY) < 8.0 && abs(origDY[i + 1] - mY) < 8.0 {
                deltasY[i] = mY
            }
            if abs(origDR[i] - mR) > spikeRollRad {
                deltasRoll[i] = mR
            }
            // Zona morta sutil reduz deriva aleatoria em ambientes estaveis
            if abs(deltasX[i]) < 0.35 { deltasX[i] *= 0.35 }
            if abs(deltasY[i]) < 0.35 { deltasY[i] *= 0.35 }
        }
    }

    var rawX = [Double](repeating: 0.0, count: nFrames)
    var rawY = [Double](repeating: 0.0, count: nFrames)
    var rawRoll = [Double](repeating: 0.0, count: nFrames)
    let leak = useHomography ? 0.962 : 0.94
    let leakRoll = useHomography ? 0.935 : 0.90
    for i in 1..<nFrames {
        rawX[i] = rawX[i - 1] * leak + deltasX[i]
        rawY[i] = rawY[i - 1] * leak + deltasY[i]
        rawRoll[i] = rawRoll[i - 1] * leakRoll + deltasRoll[i]
    }

    var smoothX = rawX
    var smoothY = rawY
    var smoothRoll = rawRoll
    if useHomography {
        // Janela bidirecional calibrada (~1.0s a 2.0s): absorve quebra-molas sem gerar deriva lateral em reta
        let sigmaXY = max(3.5, Double(smoothPasses) * 0.50)
        let sigmaR = max(2.5, Double(smoothPasses) * 0.38)
        smoothX = gaussianSmooth1D(rawX, sigma: sigmaXY)
        smoothY = gaussianSmooth1D(rawY, sigma: sigmaXY)
        smoothRoll = gaussianSmooth1D(rawRoll, sigma: sigmaR)
    } else {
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
            let cxOff = compX[i]
            let cyOff = compY[i]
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
            reqZoom[i] = min(1.15, max(1.0, zNeed))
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
        let cx = max(0, min(pad * 2, pad - Int(round(compX[i]))))
        let cy = max(0, min(pad * 2, pad + Int(round(compY[i]))))
        lines.append(String(format: "%.6f crop x %d, crop y %d;", t, cx, cy))
    }
    try lines.joined(separator: "\n").write(toFile: outPath, atomically: true, encoding: .utf8)
    print("OK_TRACK frames=\(compX.count) pad=\(pad) smooth=\(smoothPasses)")
    exit(0)
}

let fullRect = CGRect(x: 0, y: 0, width: w, height: h)
let cx = Double(w) * 0.5
let cy = Double(h) * 0.5

let skyStrength: Double = {
    if let sr = filterCfg?.sky_recovery {
        return max(0.0, min(1.0, sr))
    }
    return hdrBoost ? 0.65 : 0.0
}()

// Se rodou sem tracking (ex.: botao Corrigir So o Ceu), faz amostra rapida de ~8 frames para achar o azul real do ceu
if !doStab && skyStrength > 0.02 {
    let gen = AVAssetImageGenerator(asset: asset)
    gen.appliesPreferredTrackTransform = true
    gen.maximumSize = CGSize(width: 320, height: 180)
    gen.requestedTimeToleranceBefore = CMTime(seconds: 0.4, preferredTimescale: 600)
    gen.requestedTimeToleranceAfter = CMTime(seconds: 0.4, preferredTimescale: 600)
    for k in 0..<8 {
        let ts = effStart + effDur * (Double(k) + 0.5) / 8.0
        if let cg = try? gen.copyCGImage(at: CMTime(seconds: ts, preferredTimescale: 600), actualTime: nil) {
            _ = sampleCGMeanLumaAndSky(cg)
        }
    }
}

if skySamples >= 12 {
    hasRealSkyBlue = true
    let mr = skySumR / Double(skySamples)
    let mg = skySumG / Double(skySamples)
    let mb = skySumB / Double(skySamples)
    // Normaliza o brilho para faixa celeste natural (~0.89 no canal B) preservando matiz real do dia
    let targetB = 0.89
    let sc = targetB / max(0.25, mb)
    clipSkyR = max(0.38, min(0.72, mr * sc))
    clipSkyG = max(0.60, min(0.86, mg * sc))
    clipSkyB = max(0.82, min(0.96, mb * sc))
}

let cachedTopGradMask: CIImage? = {
    guard let grad = CIFilter(name: "CILinearGradient") else { return nil }
    grad.setValue(CIVector(x: 0, y: Double(h) * 0.40), forKey: "inputPoint0")
    grad.setValue(CIColor(red: 0, green: 0, blue: 0, alpha: 1), forKey: "inputColor0")
    grad.setValue(CIVector(x: 0, y: Double(h) * 0.68), forKey: "inputPoint1")
    grad.setValue(CIColor(red: 1, green: 1, blue: 1, alpha: 1), forKey: "inputColor1")
    return grad.outputImage?.cropped(to: fullRect)
}()

let cachedSkyFillGrad: CIImage? = {
    guard let grad = CIFilter(name: "CILinearGradient") else { return nil }
    let satScale = hasRealSkyBlue ? 1.0 : 0.45
    let avgM = (clipSkyR + clipSkyG + clipSkyB) / 3.0
    let topR = avgM + (clipSkyR - avgM) * satScale
    let topG = avgM + (clipSkyG - avgM) * satScale
    let topB = avgM + (clipSkyB - avgM) * satScale
    let horR = topR * 0.40 + 0.90 * 0.60
    let horG = topG * 0.40 + 0.92 * 0.60
    let horB = topB * 0.40 + 0.94 * 0.60
    grad.setValue(CIVector(x: 0, y: Double(h) * 0.42), forKey: "inputPoint0")
    grad.setValue(CIColor(red: horR, green: horG, blue: horB, alpha: 1), forKey: "inputColor0")
    grad.setValue(CIVector(x: 0, y: Double(h) * 0.98), forKey: "inputPoint1")
    grad.setValue(CIColor(red: topR, green: topG, blue: topB, alpha: 1), forKey: "inputColor1")
    return grad.outputImage?.cropped(to: fullRect)
}()

/// Opcao 1 (Highlight Filmic Shoulder) + Opcao 2 (Degrade Celeste Real em areas lavadas de baixa croma no topo).
func recoverClippedHighlights(_ img: CIImage, strength: Double) -> CIImage {
    let s = max(0.0, min(1.0, strength))
    if s < 0.02 { return img.cropped(to: fullRect) }

    // Calcula mascara na imagem original (antes de comprimir altas luzes) para pegar so regioes realmente estouradas
    let lumaThresh = 0.89 - 0.08 * s
    let lumaSlope = 6.5
    var lumaMask = img
    if let lumaMat = CIFilter(name: "CIColorMatrix") {
        lumaMat.setValue(img, forKey: kCIInputImageKey)
        lumaMat.setValue(CIVector(x: 0.2126 * lumaSlope, y: 0.7152 * lumaSlope, z: 0.0722 * lumaSlope, w: 0), forKey: "inputRVector")
        lumaMat.setValue(CIVector(x: 0.2126 * lumaSlope, y: 0.7152 * lumaSlope, z: 0.0722 * lumaSlope, w: 0), forKey: "inputGVector")
        lumaMat.setValue(CIVector(x: 0.2126 * lumaSlope, y: 0.7152 * lumaSlope, z: 0.0722 * lumaSlope, w: 0), forKey: "inputBVector")
        lumaMat.setValue(CIVector(x: 0, y: 0, z: 0, w: 1), forKey: "inputAVector")
        let bias = -lumaThresh * lumaSlope
        lumaMat.setValue(CIVector(x: bias, y: bias, z: bias, w: 0), forKey: "inputBiasVector")
        if let o = lumaMat.outputImage { lumaMask = o }
    }
    if let clamp = CIFilter(name: "CIColorClamp") {
        clamp.setValue(lumaMask, forKey: kCIInputImageKey)
        clamp.setValue(CIVector(x: 0, y: 0, z: 0, w: 0), forKey: "inputMinComponents")
        clamp.setValue(CIVector(x: 1, y: 1, z: 1, w: 1), forKey: "inputMaxComponents")
        if let o = clamp.outputImage { lumaMask = o }
    }

    var grayImg = img
    if let gMat = CIFilter(name: "CIColorMatrix") {
        gMat.setValue(img, forKey: kCIInputImageKey)
        gMat.setValue(CIVector(x: 0.2126, y: 0.7152, z: 0.0722, w: 0), forKey: "inputRVector")
        gMat.setValue(CIVector(x: 0.2126, y: 0.7152, z: 0.0722, w: 0), forKey: "inputGVector")
        gMat.setValue(CIVector(x: 0.2126, y: 0.7152, z: 0.0722, w: 0), forKey: "inputBVector")
        gMat.setValue(CIVector(x: 0, y: 0, z: 0, w: 1), forKey: "inputAVector")
        if let o = gMat.outputImage { grayImg = o }
    }
    var lowSatMask = lumaMask
    if let diffF = CIFilter(name: "CIDifferenceBlendMode") {
        diffF.setValue(img, forKey: kCIInputImageKey)
        diffF.setValue(grayImg, forKey: kCIInputBackgroundImageKey)
        if let diff = diffF.outputImage, let invMat = CIFilter(name: "CIColorMatrix") {
            let k = -11.5
            invMat.setValue(diff, forKey: kCIInputImageKey)
            invMat.setValue(CIVector(x: k, y: k, z: k, w: 0), forKey: "inputRVector")
            invMat.setValue(CIVector(x: k, y: k, z: k, w: 0), forKey: "inputGVector")
            invMat.setValue(CIVector(x: k, y: k, z: k, w: 0), forKey: "inputBVector")
            invMat.setValue(CIVector(x: 0, y: 0, z: 0, w: 1), forKey: "inputAVector")
            invMat.setValue(CIVector(x: 1, y: 1, z: 1, w: 0), forKey: "inputBiasVector")
            if let o = invMat.outputImage { lowSatMask = o }
        }
    }
    if let clamp2 = CIFilter(name: "CIColorClamp") {
        clamp2.setValue(lowSatMask, forKey: kCIInputImageKey)
        clamp2.setValue(CIVector(x: 0, y: 0, z: 0, w: 0), forKey: "inputMinComponents")
        clamp2.setValue(CIVector(x: 1, y: 1, z: 1, w: 1), forKey: "inputMaxComponents")
        if let o = clamp2.outputImage { lowSatMask = o }
    }

    var finalMask = lumaMask
    if let m1 = CIFilter(name: "CIMultiplyCompositing") {
        m1.setValue(lumaMask, forKey: kCIInputImageKey)
        m1.setValue(lowSatMask, forKey: kCIInputBackgroundImageKey)
        if let o = m1.outputImage { finalMask = o }
    }
    if let topG = cachedTopGradMask, let m2 = CIFilter(name: "CIMultiplyCompositing") {
        m2.setValue(finalMask, forKey: kCIInputImageKey)
        m2.setValue(topG, forKey: kCIInputBackgroundImageKey)
        if let o = m2.outputImage { finalMask = o.cropped(to: fullRect) }
    }
    let mixCap = min(0.78, 0.20 + 0.58 * s)
    if let scaleMat = CIFilter(name: "CIColorMatrix") {
        scaleMat.setValue(finalMask, forKey: kCIInputImageKey)
        scaleMat.setValue(CIVector(x: mixCap, y: 0, z: 0, w: 0), forKey: "inputRVector")
        scaleMat.setValue(CIVector(x: 0, y: mixCap, z: 0, w: 0), forKey: "inputGVector")
        scaleMat.setValue(CIVector(x: 0, y: 0, z: mixCap, w: 0), forKey: "inputBVector")
        scaleMat.setValue(CIVector(x: 0, y: 0, z: 0, w: 1), forKey: "inputAVector")
        if let o = scaleMat.outputImage { finalMask = o }
    }
    if let maskBlur = CIFilter(name: "CIGaussianBlur") {
        maskBlur.setValue(finalMask.clampedToExtent(), forKey: kCIInputImageKey)
        maskBlur.setValue(2.5, forKey: kCIInputRadiusKey)
        if let o = maskBlur.outputImage { finalMask = o.cropped(to: fullRect) }
    }

    // Opcao 1: Recuperacao suave de altas luzes + ombro Filmic sem escurecer meios-tons
    var outImg = img
    if let hs = CIFilter(name: "CIHighlightShadowAdjust") {
        hs.setValue(outImg, forKey: kCIInputImageKey)
        hs.setValue(max(0.58, 1.0 - 0.34 * s), forKey: "inputHighlightAmount")
        hs.setValue(0.0, forKey: "inputShadowAmount")
        hs.setValue(14.0, forKey: "inputRadius")
        if let o = hs.outputImage { outImg = o }
    }
    if let preTc = CIFilter(name: "CIToneCurve") {
        preTc.setValue(outImg, forKey: kCIInputImageKey)
        preTc.setValue(CIVector(x: 0.0, y: 0.0), forKey: "inputPoint0")
        preTc.setValue(CIVector(x: 0.35, y: 0.35), forKey: "inputPoint1")
        preTc.setValue(CIVector(x: 0.65, y: 0.65), forKey: "inputPoint2")
        preTc.setValue(CIVector(x: 0.84, y: 0.84 - 0.03 * s), forKey: "inputPoint3")
        preTc.setValue(CIVector(x: 1.0, y: 1.0 - 0.06 * s), forKey: "inputPoint4")
        if let o = preTc.outputImage { outImg = o }
    }

    if let skyGrad = cachedSkyFillGrad, let blend = CIFilter(name: "CIBlendWithMask") {
        blend.setValue(skyGrad, forKey: kCIInputImageKey)
        blend.setValue(outImg, forKey: kCIInputBackgroundImageKey)
        blend.setValue(finalMask, forKey: kCIInputMaskImageKey)
        if let o = blend.outputImage { outImg = o.cropped(to: fullRect) }
    }
    return outImg.cropped(to: fullRect)
}

/// Aplica na Metal GPU todos os ajustes do Studio em 16-bit float numa unica passada.
func applyStudioGPUFilters(_ inputImg: CIImage, cfg: StudioFilterConfig?) -> CIImage {
    var img = inputImg
    guard let cfg = cfg else {
        if skyStrength > 0.02 {
            img = recoverClippedHighlights(img, strength: skyStrength)
            if let vib = CIFilter(name: "CIVibrance") {
                vib.setValue(img, forKey: kCIInputImageKey)
                vib.setValue(0.06, forKey: "inputAmount")
                if let o = vib.outputImage { img = o }
            }
        }
        return img.cropped(to: fullRect)
    }

    let qualP = max(0, min(20, cfg.qual_passes ?? 0))
    let denoiseVal = max(0.0, min(8.0, cfg.denoise ?? 1.5))
    let sharpVal = max(0.0, min(1.0, cfg.sharpness ?? 0.25))
    let isoVal = max(-0.35, min(0.40, cfg.iso_gain ?? 0.0))
    let contrastVal = max(0.65, min(1.70, cfg.contrast ?? 1.04))
    let gammaVal = max(0.65, min(1.70, cfg.gamma ?? 0.98))
    let satVal = max(0.40, min(1.90, cfg.saturation ?? 1.05))
    let tempVal = max(-0.25, min(0.25, cfg.temp ?? 0.0))
    let wmMode = (cfg.watermark ?? "off").lowercased()

    // Watermark delogo/crop
    if wmMode == "delogo" {
        let bx = max(1.0, Double(w) * 0.006)
        let bw = max(10.0, Double(w) * 0.185)
        let bh = max(10.0, Double(h) * 0.056)
        let by = max(1.0, Double(h) * 0.014)
        let box = CGRect(x: bx, y: by, width: bw, height: bh)
        if let blur = CIFilter(name: "CIGaussianBlur") {
            blur.setValue(img.clampedToExtent(), forKey: kCIInputImageKey)
            blur.setValue(10.0, forKey: kCIInputRadiusKey)
            if let blurred = blur.outputImage?.cropped(to: box) {
                img = blurred.composited(over: img)
            }
        }
    } else if wmMode == "crop" {
        let cutH = Double(h) * 0.08
        let srcCrop = CGRect(x: 0, y: cutH, width: Double(w), height: Double(h) - cutH)
        let sx = Double(w) / srcCrop.width
        let sy = Double(h) / srcCrop.height
        img = img.cropped(to: srcCrop)
            .transformed(by: CGAffineTransform(translationX: 0, y: -cutH).scaledBy(x: sx, y: sy))
            .cropped(to: fullRect)
    }

    // Recupera ceu e altas luzes ANTES do contraste/saturacao
    if skyStrength > 0.02 {
        img = recoverClippedHighlights(img, strength: skyStrength)
    }

    // Limpeza espacial + nitidez em GPU
    if qualP > 0 || denoiseVal > 0.05 {
        let dnLvl = min(0.055, 0.004 + denoiseVal * 0.0038 + Double(qualP) * 0.0012)
        let dnSharp = min(0.85, 0.25 + sharpVal * 0.50)
        if let nr = CIFilter(name: "CINoiseReduction") {
            nr.setValue(img, forKey: kCIInputImageKey)
            nr.setValue(dnLvl, forKey: "inputNoiseLevel")
            nr.setValue(dnSharp, forKey: "inputSharpness")
            if let o = nr.outputImage { img = o }
        }
    }

    let effSharp = qualP > 0
        ? min(0.85, sharpVal * 0.78 + min(0.28, Double(qualP) * 0.022))
        : sharpVal
    if effSharp > 0.02 {
        if let sh = CIFilter(name: "CISharpenLuminance") {
            sh.setValue(img, forKey: kCIInputImageKey)
            sh.setValue(effSharp, forKey: kCIInputSharpnessKey)
            if let o = sh.outputImage { img = o }
        }
    }

    if let cc = CIFilter(name: "CIColorControls") {
        cc.setValue(img, forKey: kCIInputImageKey)
        cc.setValue(isoVal * 0.50, forKey: kCIInputBrightnessKey)
        cc.setValue(contrastVal, forKey: kCIInputContrastKey)
        cc.setValue(satVal, forKey: kCIInputSaturationKey)
        if let o = cc.outputImage { img = o }
    }

    if abs(gammaVal - 1.0) >= 0.005 {
        if let gm = CIFilter(name: "CIGammaAdjust") {
            gm.setValue(img, forKey: kCIInputImageKey)
            gm.setValue(1.0 / gammaVal, forKey: "inputPower")
            if let o = gm.outputImage { img = o }
        }
    }

    if abs(tempVal) >= 0.005 {
        if let tt = CIFilter(name: "CITemperatureAndTint") {
            tt.setValue(img, forKey: kCIInputImageKey)
            tt.setValue(CIVector(x: 6500.0, y: 0.0), forKey: "inputNeutral")
            tt.setValue(CIVector(x: 6500.0 - tempVal * 2600.0, y: 0.0), forKey: "inputTargetNeutral")
            if let o = tt.outputImage { img = o }
        }
    }

    if cfg.gpu_hdr ?? true {
        if let tc = CIFilter(name: "CIToneCurve") {
            tc.setValue(img, forKey: kCIInputImageKey)
            tc.setValue(CIVector(x: 0.0, y: 0.0), forKey: "inputPoint0")
            tc.setValue(CIVector(x: 0.25, y: 0.25), forKey: "inputPoint1")
            tc.setValue(CIVector(x: 0.50, y: 0.50), forKey: "inputPoint2")
            tc.setValue(CIVector(x: 0.78, y: 0.75), forKey: "inputPoint3")
            tc.setValue(CIVector(x: 1.0, y: 0.92), forKey: "inputPoint4")
            if let o = tc.outputImage { img = o }
        }
        if let vib = CIFilter(name: "CIVibrance") {
            vib.setValue(img, forKey: kCIInputImageKey)
            vib.setValue(0.06, forKey: "inputAmount")
            if let o = vib.outputImage { img = o }
        }
    }

    return img.cropped(to: fullRect)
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
        AVVideoAverageBitRateKey: Int(targetBitrateMbps * 1_000_000.0),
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

// Producer -> Consumer limitado a 2 frames BGRA na RAM (VideoToolbox Decoder <-> Metal GPU + Encoder)
let renderQueue = BoundedSlotQueue<CVPixelBuffer>(capacity: 2)
let decRenderThread = DispatchQueue(label: "cammac.v2.render.decoder", qos: .userInitiated)
decRenderThread.async {
    var count = 0
    while count < targetFrames {
        var gotFrame = false
        autoreleasepool {
            if let sbuf = rOut2.copyNextSampleBuffer(),
               let pb = CMSampleBufferGetImageBuffer(sbuf) {
                renderQueue.push(pb)
                count += 1
                gotFrame = true
            }
        }
        if !gotFrame { break }
    }
    renderQueue.close()
}

func frameTransform(_ i: Int) -> CGAffineTransform {
    guard doStab, i >= 0, i < compX.count else { return .identity }
    let sx = compX[i]
    let sy = compY[i]
    if renderV2Gpu && i < compRoll.count && i < smoothZoom.count {
        let z = smoothZoom[i]
        let roll = compRoll[i]
        return CGAffineTransform(translationX: cx + sx, y: cy + sy)
            .rotated(by: roll)
            .scaledBy(x: z, y: z)
            .translatedBy(x: -cx, y: -cy)
    }
    if overscan > 1.001 {
        return CGAffineTransform(translationX: cx, y: cy)
            .scaledBy(x: overscan, y: overscan)
            .translatedBy(x: -cx + sx, y: -cy + sy)
    }
    return CGAffineTransform(translationX: sx, y: sy)
}

func needsTemporalBorderFill(_ tf: CGAffineTransform) -> Bool {
    let inv = tf.inverted()
    let corners = [
        CGPoint(x: 0.0, y: 0.0),
        CGPoint(x: Double(w), y: 0.0),
        CGPoint(x: 0.0, y: Double(h)),
        CGPoint(x: Double(w), y: Double(h))
    ]
    for pt in corners {
        let srcPt = pt.applying(inv)
        if srcPt.x < -0.5 || srcPt.x > Double(w) + 0.5 || srcPt.y < -0.5 || srcPt.y > Double(h) + 0.5 {
            return true
        }
    }
    return false
}

var idx = 0
var prevPB: CVPixelBuffer? = nil
var curPB: CVPixelBuffer? = renderQueue.pop()
while let activePB = curPB {
    let nextPB: CVPixelBuffer? = renderQueue.pop()
    if doStab && idx >= compX.count { break }
    autoreleasepool {
        let curRaw = applyLinearLensIfNeeded(CIImage(cvPixelBuffer: activePB, options: [.colorSpace: NSNull()]))
        var img = curRaw

        if doStab {
            let tf = frameTransform(idx)
            if renderV2Gpu && needsTemporalBorderFill(tf) {
                var comp = curRaw.clampedToExtent().transformed(by: tf).cropped(to: fullRect)
                if let pPB = prevPB, idx > 0 {
                    let pImg = applyLinearLensIfNeeded(CIImage(cvPixelBuffer: pPB, options: [.colorSpace: NSNull()]))
                        .transformed(by: frameTransform(idx - 1))
                        .cropped(to: fullRect)
                    comp = pImg.composited(over: comp)
                }
                if let nPB = nextPB, (idx + 1) < compX.count {
                    let nImg = applyLinearLensIfNeeded(CIImage(cvPixelBuffer: nPB, options: [.colorSpace: NSNull()]))
                        .transformed(by: frameTransform(idx + 1))
                        .cropped(to: fullRect)
                    comp = nImg.composited(over: comp)
                }
                let fg = curRaw.transformed(by: tf).cropped(to: fullRect)
                img = fg.composited(over: comp).cropped(to: fullRect)
            } else {
                img = curRaw.clampedToExtent().transformed(by: tf).cropped(to: fullRect)
            }
        }

        // Suavizacao temporal sutil de exposicao (evita piscadas sol <-> sombra)
        if hdrBoost && idx < rawLuma.count && idx < smoothLuma.count {
            let ratio = smoothLuma[idx] / max(0.05, rawLuma[idx])
            let dEV = max(-0.15, min(0.15, log2(max(0.5, ratio)) * 0.40))
            if abs(dEV) >= 0.015, let expF = CIFilter(name: "CIExposureAdjust") {
                expF.setValue(img, forKey: kCIInputImageKey)
                expF.setValue(dEV, forKey: kCIInputEVKey)
                if let o = expF.outputImage { img = o.cropped(to: fullRect) }
            }
        }

        img = applyStudioGPUFilters(img, cfg: filterCfg)

        while !wIn.isReadyForMoreMediaData { Thread.sleep(forTimeInterval: 0.001) }
        var outPB: CVPixelBuffer?
        CVPixelBufferPoolCreatePixelBuffer(nil, adaptor.pixelBufferPool!, &outPB)
        if let dstPB = outPB {
            ciCtx.render(img, to: dstPB, bounds: fullRect, colorSpace: nil)
            let pts = CMTimeMultiply(frameDur, multiplier: Int32(idx))
            adaptor.append(dstPB, withPresentationTime: pts)
        }
    }
    prevPB = activePB
    curPB = nextPB
    idx += 1
    if idx % 15 == 0 {
        thermalGuard.throttleIfNeeded()
    }
}

wIn.markAsFinished()
let sem = DispatchSemaphore(value: 0)
writer.finishWriting { sem.signal() }
sem.wait()

let (_, peakTherm) = thermalGuard.snapshot()
let peakName = ["nominal", "fair", "serious", "critical"][min(3, max(0, peakTherm))]
print("OK frames=\(idx) stab=\(doStab ? 1 : 0) hdr=\(hdrBoost ? 1 : 0) smooth=\(smoothPasses) singlepass=\(filterCfg != nil ? 1 : 0) peak_thermal=\(peakName)")
