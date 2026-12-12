// Minimal Ascend 910B4 real-silicon micro-probe template.
// Features: shared GM allocation, RO-192 cold-L2 flush, Fwd+Rev (ABBA) loop,
// --shift-icache Blk=1 cursor advance, 50 MHz get_sys_cnt() trace dump,
// and poisoned output buffer FP64 accuracy verification (--check).
//
// Compile on Ascend 910B4:
//   bisheng -x asc --npu-arch=dav-2201 -O2 -std=c++17 -DL2_CACHE_HINT \
//     -I"${ASCEND_HOME_PATH}/include" -I"${ASCEND_HOME_PATH}/include/experiment/runtime" \
//     -L"${ASCEND_HOME_PATH}/lib64" -lruntime -lascendcl -lm \
//     probe_template.cpp -o probe
//
// Usage:
//   ./probe --check                    # Poisoned-buffer FP64 accuracy check
//   ./probe                            # Fwd+Rev (ABBA) timed loop for msprof
//   ./probe --shift-icache             # Insert Blk=1 cursor shift between launches
//   ./probe --trace trace.bin          # Dump 64B-aligned get_sys_cnt() uint64_t[N*8] to file

#include <acl/acl.h>
#include "kernel_operator.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

using namespace AscendC;

static constexpr uint32_t kFlushCores = 40;
static constexpr uint32_t kFlushChunkElems = 4096;  // 16 KB per chunk
static constexpr uint32_t kFlushItersPerCore = 320; // 40 * 320 * 16 KB = 200 MiB (> 192 MiB)
static constexpr uint32_t kFlushTotalElems = kFlushCores * kFlushItersPerCore * kFlushChunkElems;

static constexpr uint32_t kTileElems = 4096;        // 16 KB tile (float32)

// Read-only >192 MiB flush kernel to cleanly evict 96 MiB L2 without dirty writebacks.
extern "C" __global__ __aicore__ void k_flush_ro192(GM_ADDR flushGm) {
    const uint32_t cid = GetBlockIdx();
    if (cid >= kFlushCores) {
        return;
    }
    TPipe pipe;
    TQue<QuePosition::VECIN, 1> inQue;
    pipe.InitBuffer(inQue, 1, kFlushChunkElems * sizeof(float));

    GlobalTensor<float> gFlush;
    gFlush.SetGlobalBuffer(reinterpret_cast<__gm__ float*>(flushGm) +
                           static_cast<uint64_t>(cid) * kFlushItersPerCore * kFlushChunkElems);

    for (uint32_t i = 0; i < kFlushItersPerCore; ++i) {
        LocalTensor<float> ub = inQue.AllocTensor<float>();
        DataCopy(ub, gFlush[i * kFlushChunkElems], kFlushChunkElems);
        inQue.EnQue(ub);
        ub = inQue.DeQue<float>();
        inQue.FreeTensor(ub);
    }
    PipeBarrier<PIPE_ALL>();
}

// Single-core cursor-advance kernel for --shift-icache cold-ICache sensitivity probes.
extern "C" __global__ __aicore__ void k_shift_icache(GM_ADDR scratchGm) {
    if (GetBlockIdx() == 0 && scratchGm != nullptr) {
        __gm__ volatile uint64_t* p = reinterpret_cast<__gm__ volatile uint64_t*>(scratchGm);
        *p = get_sys_cnt();
    }
}

// Candidate kernel template: y[i] = x[i] + (bias ? bias[i] : 0.0f) + 1.0f, with optional sys_cnt dump.
template <bool kRecordTrace>
__aicore__ inline void run_add_body(GM_ADDR xGm, GM_ADDR biasGm, GM_ADDR yGm,
                                    GM_ADDR traceGm, uint32_t totalElems) {
    const uint64_t t0 = kRecordTrace ? get_sys_cnt() : 0ULL;
    const uint32_t cid = GetBlockIdx();
    const uint32_t nCores = GetBlockNum();
    const uint32_t tiles = totalElems / kTileElems;
    const uint32_t base = (tiles / nCores) * cid + (cid < (tiles % nCores) ? cid : (tiles % nCores));
    const uint32_t count = (tiles / nCores) + (cid < (tiles % nCores) ? 1U : 0U);

    TPipe pipe;
    TQue<QuePosition::VECIN, 2> xQue, bQue;
    TQue<QuePosition::VECOUT, 2> yQue;
    pipe.InitBuffer(xQue, 2, kTileElems * sizeof(float));
    pipe.InitBuffer(bQue, 2, kTileElems * sizeof(float));
    pipe.InitBuffer(yQue, 2, kTileElems * sizeof(float));

    GlobalTensor<float> gx, gb, gy;
    gx.SetGlobalBuffer(reinterpret_cast<__gm__ float*>(xGm));
    gy.SetGlobalBuffer(reinterpret_cast<__gm__ float*>(yGm));
    const bool hasBias = (biasGm != nullptr);
    if (hasBias) {
        gb.SetGlobalBuffer(reinterpret_cast<__gm__ float*>(biasGm));
    }

    for (uint32_t t = 0; t < count; ++t) {
        const uint32_t off = (base + t) * kTileElems;
        LocalTensor<float> ux = xQue.AllocTensor<float>();
        DataCopy(ux, gx[off], kTileElems);
        xQue.EnQue(ux);

        LocalTensor<float> ub;
        if (hasBias) {
            ub = bQue.AllocTensor<float>();
            DataCopy(ub, gb[off], kTileElems);
            bQue.EnQue(ub);
        }

        ux = xQue.DeQue<float>();
        LocalTensor<float> uy = yQue.AllocTensor<float>();
        if (hasBias) {
            ub = bQue.DeQue<float>();
            Add(uy, ux, ub, kTileElems);
            Adds(uy, uy, 1.0f, kTileElems);
            bQue.FreeTensor(ub);
        } else {
            Adds(uy, ux, 1.0f, kTileElems);
        }
        xQue.FreeTensor(ux);
        yQue.EnQue(uy);

        uy = yQue.DeQue<float>();
        DataCopy(gy[off], uy, kTileElems);
        yQue.FreeTensor(uy);
    }

    if constexpr (kRecordTrace) {
        PipeBarrier<PIPE_ALL>();
        const uint64_t t1 = get_sys_cnt();
        // 64B cache-line stride (8 x uint64_t per core) avoids inter-core scalar D-cache false sharing.
        __gm__ uint64_t* slot = reinterpret_cast<__gm__ uint64_t*>(traceGm) + static_cast<uint64_t>(cid) * 8;
        slot[0] = t0;
        slot[1] = t1;
        slot[2] = t1 - t0;
        dcci(slot, SINGLE_CACHE_LINE, CACHELINE_OUT);
    }
}

extern "C" __global__ __aicore__ void k_v0_baseline(GM_ADDR x, GM_ADDR bias, GM_ADDR y,
                                                    GM_ADDR trace, uint32_t n) {
    run_add_body<false>(x, bias, y, trace, n);
}

extern "C" __global__ __aicore__ void k_v1_traced(GM_ADDR x, GM_ADDR bias, GM_ADDR y,
                                                  GM_ADDR trace, uint32_t n) {
    run_add_body<true>(x, bias, y, trace, n);
}

#ifndef __CCE_KT_TEST__
#define ACL_CHECK(call)                                                                     \
    do {                                                                                    \
        aclError _e = (call);                                                               \
        if (_e != ACL_SUCCESS) {                                                            \
            std::fprintf(stderr, "ACL error %d at %s:%d\n", int(_e), __FILE__, __LINE__);   \
            std::exit(1);                                                                   \
        }                                                                                   \
    } while (0)

int main(int argc, char** argv) {
    bool doCheck = false;
    bool shiftIcache = false;
    const char* traceOutPath = nullptr;
    uint32_t blk = 40;
    uint32_t totalElems = 40 * 64 * kTileElems; // 40 MiB float32

    for (int i = 1; i < argc; ++i) {
        if (std::strcmp(argv[i], "--check") == 0) doCheck = true;
        else if (std::strcmp(argv[i], "--shift-icache") == 0) shiftIcache = true;
        else if (std::strcmp(argv[i], "--trace") == 0 && i + 1 < argc) traceOutPath = argv[++i];
        else if (std::strcmp(argv[i], "--blk") == 0 && i + 1 < argc) blk = static_cast<uint32_t>(std::atoi(argv[++i]));
    }

    ACL_CHECK(aclInit(nullptr));
    ACL_CHECK(aclrtSetDevice(0));
    aclrtStream stream = nullptr;
    ACL_CHECK(aclrtCreateStream(&stream));

    const size_t dataBytes = static_cast<size_t>(totalElems) * sizeof(float);
    const size_t flushBytes = static_cast<size_t>(kFlushTotalElems) * sizeof(float);
    const size_t traceBytes = static_cast<size_t>(blk) * 8 * sizeof(uint64_t);

    // Single shared GM allocation reused across all candidates to eliminate DRAM-stack bias.
    void *dX = nullptr, *dB = nullptr, *dY = nullptr, *dFlush = nullptr, *dTrace = nullptr, *dScratch = nullptr;
    ACL_CHECK(aclrtMalloc(&dX, dataBytes, ACL_MEM_MALLOC_HUGE_FIRST));
    ACL_CHECK(aclrtMalloc(&dB, dataBytes, ACL_MEM_MALLOC_HUGE_FIRST));
    ACL_CHECK(aclrtMalloc(&dY, dataBytes, ACL_MEM_MALLOC_HUGE_FIRST));
    ACL_CHECK(aclrtMalloc(&dFlush, flushBytes, ACL_MEM_MALLOC_HUGE_FIRST));
    ACL_CHECK(aclrtMalloc(&dTrace, traceBytes, ACL_MEM_MALLOC_HUGE_FIRST));
    ACL_CHECK(aclrtMalloc(&dScratch, 64, ACL_MEM_MALLOC_HUGE_FIRST));

    std::vector<float> hX(totalElems), hB(totalElems), hY(totalElems);
    for (uint32_t i = 0; i < totalElems; ++i) {
        hX[i] = static_cast<float>((int(i % 251) - 125)) * 0.01f;
        hB[i] = static_cast<float>((int(i % 199) - 99)) * 0.005f;
    }
    ACL_CHECK(aclrtMemcpy(dX, dataBytes, hX.data(), dataBytes, ACL_MEMCPY_HOST_TO_DEVICE));
    ACL_CHECK(aclrtMemcpy(dB, dataBytes, hB.data(), dataBytes, ACL_MEMCPY_HOST_TO_DEVICE));
    ACL_CHECK(aclrtMemset(dFlush, flushBytes, 0x3F, flushBytes));

    if (doCheck) {
        // Test both hasBias=1 and hasBias=0 (nullptr) against FP64 reference with poisoned output.
        for (int hasBias : {1, 0}) {
            ACL_CHECK(aclrtMemset(dY, dataBytes, 0x5A, dataBytes)); // Poison output buffer
            k_v0_baseline<<<blk, nullptr, stream>>>(dX, hasBias ? dB : nullptr, dY, dTrace, totalElems);
            ACL_CHECK(aclrtSynchronizeStream(stream));
            ACL_CHECK(aclrtMemcpy(hY.data(), dataBytes, dY, dataBytes, ACL_MEMCPY_DEVICE_TO_HOST));

            double maxAbsErr = 0.0;
            for (uint32_t i = 0; i < totalElems; ++i) {
                const double ref = static_cast<double>(hX[i]) + (hasBias ? static_cast<double>(hB[i]) : 0.0) + 1.0;
                maxAbsErr = std::max(maxAbsErr, std::fabs(static_cast<double>(hY[i]) - ref));
            }
            std::printf("[CHECK] hasBias=%d max_abs_err=%.3e %s\n",
                        hasBias, maxAbsErr, maxAbsErr < 1e-5 ? "PASS" : "FAIL");
            if (!(maxAbsErr < 1e-5)) {
                return 1;
            }
        }
    } else if (traceOutPath != nullptr) {
        ACL_CHECK(aclrtMemset(dTrace, traceBytes, 0, traceBytes));
        k_flush_ro192<<<kFlushCores, nullptr, stream>>>(dFlush);
        k_v1_traced<<<blk, nullptr, stream>>>(dX, dB, dY, dTrace, totalElems);
        ACL_CHECK(aclrtSynchronizeStream(stream));

        std::vector<uint64_t> hTrace(static_cast<size_t>(blk) * 8);
        ACL_CHECK(aclrtMemcpy(hTrace.data(), traceBytes, dTrace, traceBytes, ACL_MEMCPY_DEVICE_TO_HOST));
        FILE* fp = std::fopen(traceOutPath, "wb");
        if (!fp) {
            std::perror("fopen");
            return 1;
        }
        std::fwrite(hTrace.data(), sizeof(uint64_t), hTrace.size(), fp);
        std::fclose(fp);
        std::printf("[TRACE] Wrote %u cores x 8 uint64_t (64B stride; parse with --binary --stride 8) to %s\n", blk, traceOutPath);
    } else {
        // Symmetric Fwd + Rev (ABBA) loop: 5 prewarm + 5 timed per pass -> rows[5:10] + rows[15:20].
        auto launch = [&](int idx) {
            k_flush_ro192<<<kFlushCores, nullptr, stream>>>(dFlush);
            if (shiftIcache) {
                k_shift_icache<<<1, nullptr, stream>>>(dScratch);
            }
            if (idx == 0) {
                k_v0_baseline<<<blk, nullptr, stream>>>(dX, dB, dY, dTrace, totalElems);
            } else {
                k_v1_traced<<<blk, nullptr, stream>>>(dX, dB, dY, dTrace, totalElems);
            }
        };
        const int orderFwd[2] = {0, 1};
        const int orderRev[2] = {1, 0};
        for (const int* order : {orderFwd, orderRev}) {
            for (int k = 0; k < 2; ++k) {
                for (int rep = 0; rep < 10; ++rep) {
                    launch(order[k]);
                }
            }
        }
        ACL_CHECK(aclrtSynchronizeStream(stream));
    }

    aclrtFree(dScratch);
    aclrtFree(dTrace);
    aclrtFree(dFlush);
    aclrtFree(dY);
    aclrtFree(dB);
    aclrtFree(dX);
    aclrtDestroyStream(stream);
    aclrtResetDevice(0);
    aclFinalize();
    return 0;
}
#endif
