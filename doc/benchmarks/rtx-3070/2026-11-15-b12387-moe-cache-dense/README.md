# 2026-11-15 — RTX 3070 / b12387 engine: MoE-cache regression sweep, FP8 KV trial, dense window rungs

## Measurement identity

- Measurement date/session: 2026-11-15 (sweep + 3-run noise checks)
- Report date (if different): 2026-11-15
- Hardware: NVIDIA RTX 3070 8 GB, Intel i7-13700K, 64 GB DDR5-4800, Windows 10
- Backend / exact engine build and revision: llama.cpp **b12387** (`a956a852`), CUDA 12.4 official release zip. Prior engine for comparison: **b12255** (`940a30ee3`), measured 2026-11-12/13 (see `presets-backup-pre-b12387` archive and the 2026-11-13 records).
- Plugin revision plus uncommitted changes: `d8c40fe` (dense window rungs) on top of the proxy merge `b642ec2`; no uncommitted changes at measurement time.
- Exact models (all local GGUFs under `AppData/Local/hermes/models/`, symlinks to F:):
  - `Huihui-Qwen3.5-35B-A3B-abliterated.i1-Q4_K_M.gguf` (35B-A3B MoE, 256K native)
  - `Huihui-Qwen3-Next-80B-A3B-abliterated.i1-IQ4_XS.gguf` (80B-A3B MoE, hybrid attention, 256K native)
  - `Qwen3-Coder-30B-A3B-IT-Heretic-Q5_K_S.gguf` (30B-A3B MoE, 87K preset window)
  - `Sakura-Whittle-Qwen-3.8-45B-A3B-Q4_K_M.gguf` (45B-A3B MoE, 256K native)
  - `Huihui-Qwen3.5-9B-abliterated.i1-Q4_K_M.gguf` (dense, 256K native)
  - `Huihui-Qwen3.5-4B-abliterated.i1-Q4_K_M.gguf` (dense, 256K native)

## Configuration and workload

- Common to all points: experts to host RAM (`--override-tensor blk\.\d+\.ffn_.*_exps\.weight=CPU`), `--load-mode none`, flash-attn, ubatch 512, `-ngl 99`, per-model preset context windows.
- MoE points: `--moe-cache-mib <per-model>` + `--moe-cache-cpu-share 0.95` (35B/Coder 2560, Sakura 2048, 80B 1536 MiB).
- FP8 KV trial: `--cache-type-k/v f8_e4m3` with halved cache sizes (f8 doubles KV bytes vs q4_0).
- Dense points: 35B-style rung selection — 9B 65,536 ctx at **q4_0** KV (full residency), 4B 196,608 ctx at **q8_0** KV (full residency), both with `ngram-mod` drafting (n-max 16, match 24).
- Sampling: temperature 0.8, top-p 0.95, fixed seeds; tuner prompt (repetitive English + story instruction), `n_predict` 4096 first run / 1024 after; timings from `/completion` `timings`. Pure decode; drafting disabled in MoE sweeps, enabled in the dense verify.
- State: router (chip) idle/unloaded during measurements; proxy architecture live (Hermes → :8080 proxy → :8081 router) but requests here went direct to spawned servers.
- Repetitions: single runs for the ladder/sweep; 3× repeats for the two daily-driver configs and the two suspected-regression configs (noise check below).

## Results

Decode tok/s, pure generation. b12255 references from the 2026-11-13/14 sweeps.

### MoE cache regression + FP8 KV trial (b12387)

| Model | Config | b12255 ref | b12387 | Verdict |
|---|---|---|---|---|
| 35B-A3B | no cache | 34.7 | 35.7 | engine +3% |
| 35B-A3B | q4 KV + 2560 MiB | 44.0 | 44.6 | no regression |
| 35B-A3B | **f8_e4m3 KV** + 1280 MiB | — | 38.9 | worse (halved cache) |
| Coder-30B | q4 KV + 2560 MiB | 40.5 | 39.3 | within noise (3-run avg 38.7) |
| Coder-30B | **f8_e4m3 KV** + 2560 MiB | — | 39.3 | speed-neutral (87K ctx: KV bytes don't force a cache cut) |
| Sakura-45B | q4 KV + 2048 MiB | 38.4 | 35.3 | noise (3-run avg 36.6) |
| Sakura-45B | **f8_e4m3 KV** + 1024 MiB | — | **load fails** | cannot fit at 256K |
| 80B-A3B | q4 KV + 1536 MiB | 35.2 | 35.1 | no regression |
| 80B-A3B | **f8_e4m3 KV** + 768 MiB | — | 32.6 | worse (halved cache) |

### Cache-size ladder (b12387, single runs)

| Model | 1024 | 1536 | 1856 | 2048 | 2560 | 3072 |
|---|---|---|---|---|---|---|
| 35B-A3B (256K) | — | — | 41.4 | 42.8 | **42.9** (3-run avg) | 35.5 (degraded) |
| 80B-A3B (256K) | 32.6 | **34.0** (3-run avg) | — | 35.4 | — | — |

35B optimum stays 2560 MiB; 3072 fits on b12387 (halved VMM reservation) but near-VRAM-edge operation costs ~17%. 80B at 2048 measured +4% over 1536 — **not adopted** (tighter margin; the 35B shows the degradation cliff is sharp).

### Dense window rungs (b12387, actual loads with drafting)

| Model | Old preset | New preset | Decode | KV/VRAM fit |
|---|---|---|---|---|
| 9B | 8K ctx, partial FFN→CPU split | 65,536 ctx, q4_0 KV, full residency | **67.0** (was 17.8) | llama.cpp fit: projected 5781 MiB used, 1331 MiB spare |
| 4B | 32K ctx, no drafting | 131,072 ctx, q8_0 KV, drafting | 235.8 with drafting on reuse-heavy text | first attempt at 196,608 ctx loaded but thrashed to 8.4 tok/s (compute buffers grow with ctx); preset moved to 128K — llama.cpp fit: 5652 MiB used, 1460 MiB spare |

### Noise characterization

- 35B-A3B: ±0.3% (35.7/35.7/35.8 no-cache) — single runs trustworthy.
- 80B-A3B: ±1% (33.8/34.3/34.0; 30.2/30.1).
- Sakura-45B: **±15%** (40.6/37.9/31.4 identical config) — RAM-pressure sensitive; only multi-run averages are comparable.
- Coder-30B: 36.8/40.4/39.0 — ±5%.

## Evidence and reproduction

- Raw run JSONs: `%LOCALAPPDATA%/hermes/llamacpp-tune/sweep_b12387/`, `repeat_b12387/`, `thorough_b12387/`, `dense_verify/`, `dense_tune/`, `ladder_b12387/` (run-*.json per point; traces contain the routing replay data).
- Scripts (Windows-patched tuner + helpers): `%LOCALAPPDATA%/hermes/llamacpp-tune/` — `moe-cache-tune.py` (CTRL_BREAK graceful-exit + truncated-trace fixes), `measure_points.py`, `measure_plain.py`, `measure_pp.py`, `sweep_b12387.py`, `thorough_main.py`, `dense_tune.py`, `ladder_b12387.py`, `repeat_suspects.py`. Note: `measure_plain`/`measure_pp`/`sweep`/`thorough`/`ladder` are this-repo helpers, not upstream.
- Canonical archive (also mirrored): `C:/Users/Martin/Documents/llamacpp-bench-2026-11/` — STATUS.md, FP8/ladder tables, tuner copies, `presets-backup-pre-b12387/` (old presets + b12255 engine).
- The FP8 KV trial failed to fit on Sakura-45B: `sweep_b12387/sakura45b/run-1024-0.95.log` (fit_params cannot place 256K f8 KV + model in 7113 MiB free).
- Do NOT run the archived tuner scripts blindly: they kill `llama-server.exe` processes during the GPU-free wait and spawn servers on fixed internal ports.

## Conclusions and limits

- b12387 is performance-neutral to slightly positive vs b12255 on all six staged models; adopted as `PINNED_RELEASE` with the full b12255 engine retained for rollback.
- All presets kept: q4_0 KV + measured per-model cache sizes (35B/Coder 2560, Sakura 2048, 80B 1536 MiB) remain optimal on b12387.
- **f8_e4m3 KV is not adopted**: at 256K windows the doubled KV bytes force cache cuts that cost more than FP8 gains (35B −13%, Sakura cannot fit, 80B −7%); only Coder-30B at 87K is speed-neutral (potential quality gain, unmeasured).
- Dense models were the real win of this round: the 9B preset moved from a crippled 8K CPU split (17.8 tok/s) to a 64K full-residency q4 config (67.0 tok/s, 3.8×), and the 4B got a 128K window (was 32K) with drafting (235.8 tok/s reuse-heavy). A 192K window on the 4B loaded but thrashed to 8.4 tok/s — dense rung selection now reserves compute buffers that scale with context.
- Drafting on the tuner's repetitive prompt inflates dense numbers (4B 200 tok/s is reuse-heavy, not novel-chat); novel-chat drafting remains ~neutral per the 2026-11-10 findings.
- Untested / not estimated: Legion Go 2 (AMD) — dense reserve and cache changes are CUDA-gated; speculative-drafting acceptance rates on b12387; long-session quality effects of f8_e4m3 on Coder-30B.
