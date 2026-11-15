"""Tuned llama.cpp router supervisor for Hermes.

Portable across machines and models:
- Engine: downloaded once from llama.cpp releases into
  HERMES_HOME/runtimes/llamacpp-tuned/ (no absolute personal paths), or a
  user-configured path via settings.json.
- Models: a preset INI is generated for EVERY staged GGUF in Hermes' models
  directory, tuned from the GGUF header and the machine's real VRAM budget:
  MoE models get expert-to-RAM offload + q4 KV + ngram lookup drafting at the
  model's full native window; dense models that fit stay fully in VRAM.
- Lifecycle: detached watchdog kills the router tree when the gateway dies;
  models unload after 15 min without token activity.
No arbitrary commands or paths are accepted over HTTP.
"""
import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, StrictBool

router = APIRouter()

# -- paths ----------------------------------------------------------------
def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return get_hermes_home().resolve()
    except Exception:
        env = os.environ.get("HERMES_HOME")
        if env:
            return Path(env).resolve()
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "hermes"

HOME_DIR = _hermes_home()
MODELS_DIR = HOME_DIR / "models"
ENGINE_DIR = HOME_DIR / "runtimes" / "llamacpp-tuned"
IS_WIN = platform.system() == "Windows"
ENGINE = ENGINE_DIR / ("llama-server.exe" if IS_WIN else "llama-server")
PRESET = ENGINE_DIR / "presets.ini"
LOG = ENGINE_DIR / "router.log"
SETTINGS_FILE = Path(__file__).parent / "settings.json"

PINNED_RELEASE = "b12387"
ENGINE_ASSETS = {  # (system, nvidia?) -> release asset name
    ("Windows", True): "llama-{tag}-bin-win-cuda-12.4-x64.zip",
    ("Windows", False): "llama-{tag}-bin-win-vulkan-x64.zip",
    ("Linux", True): "llama-{tag}-bin-ubuntu-cuda-12.8-x64.tar.gz",
    ("Linux", False): "llama-{tag}-bin-ubuntu-x64.tar.gz",
}

GUARD_SETTING = "local_guard_fix"
LEGACY_GUARD_SETTING = "local_write_guard_bypass"   # same opt-in under its old name

DEFAULTS = {"port": 8080, "idle_unload_s": 900, "poll_s": 60,
            "moe_ctx_cap": 262144, "dense_ctx": 131072,
            # Opt-in fix (chip toggle), OFF by default. While a write_file/patch call
            # from a session on one of the staged local models is executing, the
            # plugin rebinds the guard's snapshot helper to a version that takes ONE
            # metadata view (os.stat) and leaves byte identity to its sha256 -- this
            # filesystem's os.fstat/os.stat st_ctime_ns mismatch otherwise stops the
            # guard recording a whole-file baseline, so write_file refuses legitimate
            # overwrites. Sessions on other providers keep the shipped helper.
            "local_guard_fix": False,
            # Optional overrides for non-default machines (settings.json):
            # "engine_path": "<path to an existing llama-server binary>" —
            #   wins over everything (use your own CUDA/Vulkan/ROCm build);
            # "backend": "cuda"|"vulkan"|"cpu" — asset picked by /install
            #   instead of nvidia-smi auto-detection.
            "engine_path": "", "backend": "",
            # LAN sharing (SHARE chip): forward this machine's tuned proxy to the
            # network so a DIFFERENT Hermes gateway (e.g. the NAS backend) can use
            # these models. OFF by default. The listener forwards to 127.0.0.1:<port>
            # (the proxy), so it inherits the proxy's per-model lock -- never point it
            # at the router port. Reachability is gated by the OS firewall;
            # share_allow adds a source-IP allowlist and share_token an optional
            # bearer-token check. Empty share_allow = no IP restriction (rely on the
            # firewall); empty share_token = no auth.
            "share": False, "share_port": 8090, "share_bind": "0.0.0.0",
            "share_allow": [], "share_token": ""}

_operation = threading.Lock()
_proc = None
_sweeper = None
_sse = None
_loading = {}   # model_id -> start time (chip state)
_state = {}     # download/install progress for the chip


def _settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
    except Exception:
        return dict(DEFAULTS)


def _bypass_setting() -> bool:
    """The persisted chip choice (accepting the pre-rename key). The guard itself is
    untouched here: the plugin's pre_tool_call hook applies or removes the corrected
    snapshot helper, scoped to write calls from local-model sessions.
    """
    s = _settings()
    return bool(s.get(GUARD_SETTING, s.get(LEGACY_GUARD_SETTING, False)))


def _write_settings(patch: dict) -> None:
    """Merge *patch* into settings.json, preserving the machine overrides there."""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.update(patch)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


# -- engine acquisition ---------------------------------------------------
def _nvidia() -> bool:
    return shutil.which("nvidia-smi") is not None


def _engine_asset(tag: str) -> str:
    backend = (_settings().get("backend") or "").lower() or ("cuda" if _nvidia() else "cpu")
    if backend == "rocm":
        backend = "vulkan"  # no official HIP assets; AMD cards ride the Vulkan build
    key = (platform.system(), backend == "cuda")
    name = ENGINE_ASSETS.get(key)
    if name is None:
        if platform.system() == "Darwin":
            name = ("llama-{tag}-bin-macos-arm64-metal.tar.gz" if platform.machine() == "arm64"
                    else "llama-{tag}-bin-macos-x64-metal.tar.gz")
        else:
            raise RuntimeError(f"no engine asset mapping for {platform.system()}/{backend}")
    return name.format(tag=tag)


def _install_engine(tag: str = PINNED_RELEASE) -> None:
    """Download the llama.cpp release for this platform into ENGINE_DIR."""
    global _state
    _state = {"stage": "download", "percent": 0}
    base = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}"
    url = f"{base}/{_engine_asset(tag)}"
    tmp = ENGINE_DIR / "download.tmp"
    ENGINE_DIR.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                _state = {"stage": "download", "percent": round(100 * done / total)}
    _state = {"stage": "extract", "percent": 0}
    if url.endswith(".zip"):
        with zipfile.ZipFile(tmp) as z:
            z.extractall(ENGINE_DIR)
    else:
        with tarfile.open(tmp) as t:
            t.extractall(ENGINE_DIR)
    tmp.unlink(missing_ok=True)
    # flat or nested extraction -- find the binary (exact name; llama-server-impl.dll etc.)
    candidates = [p for p in ENGINE_DIR.rglob("llama-server.exe" if IS_WIN else "llama-server")]
    if not candidates:
        candidates = list(ENGINE_DIR.rglob("llama-server*"))
    if not candidates:
        raise RuntimeError("llama-server not found in the downloaded archive")
    exe = candidates[0]
    if exe != ENGINE:
        shutil.copy2(exe, ENGINE)
        os.chmod(ENGINE, 0o755)
    _state = {"stage": "done", "percent": 100}


def _engine_ready() -> bool:
    return ENGINE.is_file()


def _resolve_engine() -> str:
    """Engine resolution order:
    1. settings.json "engine_path" — a user-provided llama-server binary
       (e.g. an existing CUDA/Vulkan/ROCm build on another machine);
    2. Hermes' own PM-installed engine when its build is new enough
       (PM manages it, the Desktop update button upgrades it);
    3. the plugin's own copy in runtimes/llamacpp-tuned/ (outside PM's
       managed dir, so a Desktop update can never clobber it).
    """
    custom = (_settings().get("engine_path") or "").strip()
    if custom and Path(custom).is_file():
        return custom
    try:
        from hermes_cli.local_runtime.binaries import installed_engine
        eng = installed_engine(os.environ.get("LLAMACPP_TUNED_BACKEND", "auto"))
        if eng is not None:
            build = int(str(eng.tag).lstrip("b"))
            if build >= 12255 and Path(eng.binary).is_file():
                return str(eng.binary)
    except Exception:
        pass
    return str(ENGINE)


# engine actually in use right now (resolved at spawn; kept in state)
_engine_in_use: str | None = None


# -- preset generation (model-independent) --------------------------------
def _gguf_tools():
    from hermes_cli.local_runtime.gguf import model_id_from_stem, read_gguf_header
    from hermes_cli.local_runtime.estimator import profile_from_gguf
    return model_id_from_stem, read_gguf_header, profile_from_gguf


def _vram_bytes() -> int:
    """Usable VRAM budget, best effort."""
    try:
        from hermes_cli.local_runtime.hardware import probe_budget
        return int(probe_budget(planning=True).usable_vram_bytes)
    except Exception:
        return 8 << 30  # assume 8 GiB


def _generate_presets() -> int:
    """Write a tuned section for every staged GGUF. Returns the count."""
    model_id_from_stem, read_gguf_header, profile_from_gguf = _gguf_tools()
    vram = _vram_bytes()
    s = _settings()
    reserve = 2 << 30  # compute buffers + headroom
    sections, count = [], 0
    for gguf in sorted(MODELS_DIR.glob("*.gguf")):
        if gguf.is_symlink() and not gguf.exists():
            continue
        try:
            header = read_gguf_header(gguf)
            profile = profile_from_gguf(header)
        except Exception:
            continue
        model_id = model_id_from_stem(gguf.stem)
        native_ctx = profile.n_ctx_train or 32768
        kv_per_tok = max(profile.per_token_kv_f16, 1)
        # Core's layer classifier marks a layer RECURRENT only when the file gives it
        # zero KV heads. qwen3next (Qwen3-Next-80B) instead declares its hybrid split
        # in `recurrent_blocks`, which the classifier ignores, so every layer — including
        # the ~36 Gated-DeltaNet layers whose state is constant, not a growing KV cache —
        # is charged per-token KV. That overcharged the 80B ~4x (98304 B/token instead of
        # 24576) and would have cut its window from 256K to ~87K. Re-derive from the
        # blocks the file actually declares; verified on an 8 GB RTX 3070: the corrected
        # 256K preset loads (q4 KV, 5.6 GiB VRAM).
        n_recurrent = len(header.recurrent_blocks)
        if n_recurrent and not profile.recurrent_layer_count and profile.layers:
            per_layer = kv_per_tok / len(profile.layers)
            kv_per_tok = max(int(round(per_layer * (len(profile.layers) - n_recurrent))), 1)
        keys = {"model": str(gguf).replace("\\", "/"),
                "flash-attn": "on", "ubatch-size": "512"}
        _backend = (s.get("backend") or ("cuda" if _nvidia() else "cpu")).lower()
        if profile.moe:
            # experts to RAM, attention on GPU, q4 KV, lookup drafting at the
            # model's native window capped so q4 KV + buffers fit VRAM
            keys["override-tensor"] = r"blk\.\d+\.ffn_.*_exps\.weight=CPU"
            keys["cache-type-k"] = keys["cache-type-v"] = "q4_0"
            budget_kv = max(vram - reserve, 512 << 20)
            ctx = min(native_ctx, int(s["moe_ctx_cap"]),
                      int(budget_kv // (kv_per_tok * 0.5)))
            ctx = max(min(ctx, native_ctx), 4096)
            keys["ctx-size"] = str(ctx)
            keys["spec-type"] = "ngram-mod"
            keys["spec-ngram-mod-n-max"] = "10"
            keys["spec-ngram-mod-n-min"] = "2"
            keys["load-mode"] = "none"
            # MoE expert cache + CPU share (llama.cpp PR #30966, needs b12255+).
            # Measured on the 8 GB RTX 3070 (share 0.95, load-mode none), decode
            # at each model's preset ctx — all four staged MoE models gain:
            #   35B-A3B Q4_K_M   34.7 -> 44.0 tok/s (+26%, 2560 MiB, 256K ctx)
            #   Coder-30B Q5_K_S 23.9 -> 40.5 tok/s (+69%, 2560 MiB, 87K ctx)
            #   Sakura-45B Q4_K_M 34.2 -> 38.4 tok/s (+12%, 2048 MiB, 256K ctx)
            #   80B-A3B IQ4_XS   30.7 -> 35.2 tok/s (+15%, 1536 MiB, 256K ctx)
            # Cache sizes are per-model VRAM ceilings — 2560+ MiB thrashes at a
            # 256K window (llama.cpp projects 7209 vs 7113 MiB free). CUDA only:
            # the numbers come from discrete-NVIDIA bandwidth ratios (PCIe
            # 14.4 GiB/s vs DDR5 52.8 GiB/s). ROCm/Vulkan machines — e.g. the
            # Legion Go 2's AMD iGPU, where experts share UMA and there is no
            # PCIe hop for the share to beat — keep the old behavior unchanged.
            # Unmeasured MoE models default to a conservative 2048 MiB.
            _backend = (s.get("backend") or ("cuda" if _nvidia() else "cpu")).lower()
            if _backend == "cuda" and int(profile.n_ctx_train or 0) >= 32768:
                _cache = 2048
                if "35B-A3B" in gguf.stem or "Coder-30B" in gguf.stem:
                    _cache = 2560
                elif "80B-A3B" in gguf.stem:
                    _cache = 1536
                keys["moe-cache-mib"] = str(_cache)
                keys["moe-cache-cpu-share"] = "0.95"
        else:
            # dense: all weights resident, and the GGUF file size IS the GPU
            # weight bytes (the estimator overcounts >1 GiB, which forced the
            # 9B into a crippled 8K split: 17.8 vs 56.7 tok/s). Window picked
            # from Hermes' own rungs (64K floor upward), q8 KV preferred and
            # q4 KV as the fallback that reaches the floor on tight fits.
            # measured calibration (b12387, llama.cpp buffer reports):
            # GPU-side model bytes ~= 0.9x GGUF size (a CUDA_Host slice stays
            # resident), and compute buffers are ~0.7 GiB across the dense
            # rungs (9B@64K: 385 MiB, 4B@128K: 702 MiB). The flat 0.7 covers
            # both measured points and correctly rejects the 4B@192K that
            # thrashed to 8.4 tok/s.
            w = int(0.9 * os.path.getsize(gguf))
            native = profile.n_ctx_train or 65536
            floor = 65536
            rungs = sorted({r for r in (65536, 98304, 131072, 196608, 262144)
                            if r <= native}) or [min(65536, native)]
            # CUDA compute buffers grow with context: ~0.25 GiB base plus
            # ~1 GiB at the 256K rung (validated: the 4B at 192K with a flat
            # 0.25 GiB allowance "fit" and thrashed to 8.4 tok/s).
            def _compute_for(ctx_rung):
                # measured (b12387): 9B@64K 385 MiB, 4B@128K 702 MiB,
                # 4B@192K 1023 MiB -> linear in ctx
                return int((0.15 + 1.08 * (ctx_rung / 262144.0)) * (1 << 30))
            pick = None
            for mult, ctype in ((0.5, "q8_0"), (0.25, "q4_0")):
                fits = [r for r in rungs
                        if kv_per_tok * r * mult + _compute_for(r) <= vram - w]
                if fits:
                    pick = (max(fits), ctype)
                    break
            if pick and pick[0] >= floor:
                ctx, ctype = pick
                keys["ctx-size"] = str(ctx)
                keys["cache-type-k"] = keys["cache-type-v"] = ctype
            else:
                # not enough VRAM for the floor at full residency: split the
                # FFN to CPU and take the largest window the KV budget allows
                keys["override-tensor"] = r"blk\.\d+\.ffn_.*\.weight=CPU"
                keys["cache-type-k"] = keys["cache-type-v"] = "q8_0"
                keys["load-mode"] = "none"
                budget_kv = max(vram - reserve - w, 256 << 20)
                ctx = min(native, int(s["dense_ctx"]), int(budget_kv // kv_per_tok))
                keys["ctx-size"] = str(max(ctx, 4096))
            if s.get("dense_ngram"):
                keys["spec-type"] = "ngram-mod"
                keys["spec-ngram-mod-n-max"] = "16"
                keys["spec-ngram-mod-n-min"] = "2"
                keys["spec-ngram-mod-n-match"] = "24"
            else:
                # dense too big: FFN layers to CPU (attention split), q8 KV
                keys["override-tensor"] = r"blk\.\d+\.ffn_.*\.weight=CPU"
                keys["cache-type-k"] = keys["cache-type-v"] = "q8_0"
                keys["load-mode"] = "none"
                budget_kv = max(vram - reserve - w, 256 << 20)
                ctx = min(native_ctx, int(s["dense_ctx"]),
                          int(budget_kv // kv_per_tok))
                keys["ctx-size"] = str(max(ctx, 4096))
                if s.get("dense_ngram"):
                    keys["spec-type"] = "ngram-mod"
                    keys["spec-ngram-mod-n-max"] = "16"
                    keys["spec-ngram-mod-n-min"] = "2"
                    keys["spec-ngram-mod-n-match"] = "24"
        body = "\n".join(f"{k} = {v}" for k, v in keys.items())
        sections.append(f"[{model_id}]\n{body}\n")
        count += 1
    PRESET.parent.mkdir(parents=True, exist_ok=True)
    PRESET.write_text("\n".join(sections), encoding="utf-8")
    return count


# -- router control -------------------------------------------------------
def _base() -> str:
    return f"http://127.0.0.1:{_settings()['port']}"


def _req(path, body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(_base() + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _health() -> bool:
    try:
        _req("/health", timeout=3)
        return True
    except Exception:
        return False


def _models_status():
    try:
        return {m["id"]: (m.get("status") or {}).get("value", "")
                for m in _req("/models").get("data", [])}
    except Exception:
        return {}


def _loaded_models():
    return [m for m, s in _models_status().items() if s == "loaded"]


# -- load progress (the router relays per-tensor progress ONLY over its
#    /models/sse stream; /models carries just the coarse status) -----------
_progress = {}          # model_id -> {"percent","stage","ts"}
_TEXT_STAGE_SHARE = 0.85
_STALE_TTL_S = 120.0


def _pct(x):
    return max(0, min(100, round(x * 100)))


def _composite(stages, current, value):
    if not stages or current not in stages or len(stages) == 1:
        return _pct(value)
    extras = [s for s in stages if s != "text_model"]
    extra_share = (1.0 - _TEXT_STAGE_SHARE) / len(extras) if extras else 0.0
    offset = 0.0
    for stage in stages:
        share = _TEXT_STAGE_SHARE if stage == "text_model" else extra_share
        if stage == current:
            return _pct(offset + share * value)
        offset += share
    return _pct(value)


def _sse_watch():
    while True:
        try:
            req = urllib.request.Request(_base() + "/models/sse",
                                         headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(req) as resp:
                event, data = None, {}
                for raw in resp:
                    line = raw.decode(errors="replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        try:
                            payload = json.loads(line[5:].strip() or "{}")
                        except Exception:
                            payload = {}
                        if isinstance(payload, dict):
                            # b12255 shape: {"model","event","data":{"status","progress"}}
                            inner = payload.get("data")
                            data = inner if isinstance(inner, dict) else {}
                            data.setdefault("model", payload.get("model", ""))
                            data.setdefault("event", payload.get("event", ""))
                    elif line == "" and event:
                        model = str(data.get("model", ""))
                        status = str(data.get("status", ""))
                        if data.get("event", event) in ("status_change", "model_status") and model:
                            if status == "loading":
                                prog = data.get("progress") or {}
                                _progress[model] = {
                                    "percent": _composite(
                                        [str(s) for s in (prog.get("stages") or [])],
                                        str(prog.get("current", "")),
                                        prog.get("value") or 0),
                                    "stage": str(prog.get("current", "")),
                                    "ts": time.monotonic(),
                                }
                            else:
                                _progress.pop(model, None)
                        event, data = None, {}
        except Exception:
            pass
        time.sleep(3.0)  # router down -- reconnect with backoff


def _progress_state() -> dict:
    now = time.monotonic()
    for m in [m for m, e in _progress.items() if now - e["ts"] > _STALE_TTL_S]:
        _progress.pop(m, None)
    return {m: {"percent": e["percent"], "stage": e["stage"]}
            for m, e in _progress.items()}


def _idle_sweeper():
    """Unload every loaded model after idle_unload_s without token activity.

    idle_unload_s <= 0 (the UNLOAD chip's "never") disables unloading entirely.
    cfg is re-read EVERY cycle — chip changes must apply to the running sweeper
    without a gateway restart (they did not when cfg was captured at thread
    start, which kept the boot-time threshold until the next restart)."""
    last_sig, last_change = None, time.time()
    while True:
        cfg = _settings()
        time.sleep(cfg["poll_s"])
        if not _health():
            last_sig, last_change = None, time.time()
            continue
        if int(cfg.get("idle_unload_s", 900)) <= 0:
            last_sig, last_change = None, time.time()
            continue
        loaded = _loaded_models()
        if not loaded:
            last_sig, last_change = None, time.time()
            continue
        sig = _token_totals()
        if sig and sig != last_sig:
            last_sig, last_change = sig, time.time()
        elif sig == last_sig and time.time() - last_change >= cfg["idle_unload_s"]:
            for model in loaded:
                try:
                    _req("/models/unload", {"model": model}, timeout=120)
                except Exception:
                    pass
            last_sig, last_change = None, time.time()


def _token_totals() -> dict:
    """Per-loaded-model token activity signature from /metrics?model=..."""
    sig = {}
    for model in _loaded_models():
        try:
            with urllib.request.urlopen(
                    f"{_base()}/metrics?model={urllib.parse.quote(model)}", timeout=5) as r:
                text = r.read().decode(errors="replace")
        except Exception:
            continue
        totals = 0.0
        for line in text.splitlines():
            if line.startswith("#") or " " not in line:
                continue
            name, _, val = line.partition(" ")
            if name in ("llamacpp:tokens_predicted_total", "llamacpp:prompt_tokens_total"):
                try:
                    totals += float(val)
                except ValueError:
                    pass
        sig[model] = totals
    return sig


def _attach_watchdog(proc):
    """Detached watcher: if this gateway process dies, kill the router tree.

    Windows job objects are unreliable here (AssignProcessToJobObject can be
    refused when the gateway already sits inside another job). Never probe
    liveness with os.kill(pid, 0) on Windows -- os.kill TERMINATES the target.
    """
    watchdog_src = (
        "import ctypes,subprocess,sys\n"
        "SYNCHRONIZE=0x00100000; INFINITE=0xFFFFFFFF\n"
        "ppid, rpid = int(sys.argv[1]), sys.argv[2]\n"
        "h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, ppid)\n"
        "if h:\n"
        "    ctypes.windll.kernel32.WaitForSingleObject(h, INFINITE)\n"
        "subprocess.run(['taskkill','/PID',rpid,'/T','/F'], capture_output=True)\n"
        if IS_WIN else
        "import os,signal,subprocess,sys,time\n"
        "ppid, rpid = int(sys.argv[1]), int(sys.argv[2])\n"
        "while True:\n"
        "    time.sleep(2)\n"
        "    try: os.kill(ppid, 0)\n"
        "    except OSError:\n"
        "        os.kill(rpid, signal.SIGTERM); break\n")
    subprocess.Popen(
        [sys.executable, "-c", watchdog_src, str(os.getpid()), str(proc.pid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=(getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                       | getattr(subprocess, "CREATE_NO_WINDOW", 0)) if IS_WIN else 0)


def _router_port() -> int:
    """The REAL router listens here; the 8080-facing port is the plugin proxy
    (see _proxy). Hermes talks to the proxy, which serializes chat requests so
    a slow cold load cannot turn Hermes' reconnect loop into a 500-storm."""
    return int(_settings()["port"]) + 1


# -- 8080 proxy -------------------------------------------------------------
# The desktop auto-detects a llama-server on settings.port (8080) and streams
# chat through it. When a model is cold-loading, llama.cpp answers a second
# request with 500 "model limit reached" while the first holds the slot — and
# Hermes' reconnect loop retries without backoff, which hammers the router
# (12k+ rejected requests observed) and starves the original stream. The proxy
# sits on 8080, passes everything through to the router on _router_port(), and
# for chat endpoints serializes per model: retries WAIT on a lock instead of
# racing the router, and a disconnected client's queued turn is dropped rather
# than occupying the slot. Streaming (SSE) is passed through raw.

_proxy_app = FastAPI()
_proxy_server = None
_proxy_thread = None
_residency_lock = asyncio.Lock()  # router has models-max=1, including different models


def _upstream() -> str:
    return f"http://127.0.0.1:{_router_port()}"


async def _passthrough(request: Request, body: bytes | None):
    """Keep the upstream alive until the downstream consumes/closes its body."""
    import httpx
    from fastapi.responses import StreamingResponse
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in ("content-type", "accept", "authorization")}
    # Raw forwarding must not negotiate compression that the downstream did not ask for.
    headers["accept-encoding"] = "identity"
    url = _upstream() + request.url.path
    if request.url.query:
        url += "?" + str(request.url.query)
    client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5))
    try:
        req = client.build_request(request.method, url, content=body, headers=headers)
        resp = await client.send(req, stream=True)
    except BaseException as exc:
        await client.aclose()
        if not isinstance(exc, Exception):
            raise
        raise HTTPException(502, f"router unreachable: {exc}") from exc

    async def gen():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    forwarded = {k: v for k, v in resp.headers.items()
                 if k.lower() in ("content-type", "content-encoding", "cache-control")}
    return StreamingResponse(gen(), status_code=resp.status_code, headers=forwarded)


async def _proxy_any(request: Request):
    if request.method == "POST" and request.url.path in ("/models/load", "/models/unload"):
        return await _proxy_chat(request)
    body = await request.body()
    return await _passthrough(request, body or None)


_HEARTBEAT_S = 4.0
_LOAD_TIMEOUT_S = 900.0
_background_loads: set = set()


async def _check_upstream(response):
    """Preserve the engine diagnostic instead of replacing it with an HTTPX URL."""
    if response.is_error:
        raw = await response.aread()
        try:
            payload = json.loads(raw)
            error = payload.get("error", payload)
            message = error.get("message", str(error)) if isinstance(error, dict) else str(error)
        except (ValueError, AttributeError):
            message = raw.decode(errors="replace")[:2000]
        raise HTTPException(response.status_code, message or response.reason_phrase)


async def _ensure_resident(model, headers):
    """A load has its own lifetime, bounded independently of the HTTP client."""
    import httpx
    async with asyncio.timeout(_LOAD_TIMEOUT_S):
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5), headers=headers) as client:
            response = await client.get(_upstream() + "/models")
            await _check_upstream(response)
            models = response.json().get("data", [])
            match = next((m for m in models if m.get("id") == model), None)
            if match is None:
                raise HTTPException(404, f"Unknown staged model: {model}")
            if (match.get("status") or {}).get("value") == "loaded":
                return
            # /models/unload acknowledges before the child exits. The engine's
            # capacity check still counts it until its status becomes unloaded.
            # Free an old resident explicitly and wait, even on model switches
            # that did not originate from an explicit unload request.
            while True:
                busy = [m for m in models
                        if ((m.get("id") != model and (m.get("status") or {}).get("value") in ("loaded", "loading", "unloading"))
                            or (m.get("status") or {}).get("value") == "unloading")]
                if not busy:
                    break
                for other in busy:
                    if (other.get("status") or {}).get("value") == "loaded":
                        response = await client.post(_upstream() + "/models/unload", json={"model": other["id"]})
                        await _check_upstream(response)
                await asyncio.sleep(.1)
                response = await client.get(_upstream() + "/models")
                await _check_upstream(response)
                models = response.json().get("data", [])
            match = next((m for m in models if m.get("id") == model), {})
            if (match.get("status") or {}).get("value") != "loading":
                response = await client.post(_upstream() + "/models/load", json={"model": model})
                await _check_upstream(response)
            while True:
                response = await client.get(_upstream() + "/models")
                await _check_upstream(response)
                match = next((m for m in response.json().get("data", []) if m.get("id") == model), {})
                state = (match.get("status") or {}).get("value")
                if state == "loaded":
                    return
                if state not in ("loading",):
                    raise HTTPException(502, f"Model {model} did not become resident ({state})")
                await asyncio.sleep(.25)


def _release_after_load(task, lock):
    """A disconnected load retains the residency lock until the load finishes."""
    _background_loads.discard(task)
    try:
        task.exception()
    except asyncio.CancelledError:
        pass
    finally:
        lock.release()


async def _chat_exchange(request, body, model, stream, queue):
    import httpx
    from fastapi.responses import Response
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in ("content-type", "accept", "authorization")}
    headers["accept-encoding"] = "identity"
    lock = _residency_lock
    await lock.acquire()
    load = None
    try:
        if await request.is_disconnected():
            return Response(status_code=204)
        if model and request.url.path != "/models/unload":
            load = asyncio.create_task(_ensure_resident(model, headers))
            _background_loads.add(load)
            await asyncio.shield(load)
        if request.url.path == "/models/load":
            return Response(content='{"success":true}', media_type="application/json")
        async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5)) as client:
            url = _upstream() + request.url.path
            if request.url.query:
                url += "?" + request.url.query
            async with client.stream("POST", url, content=body, headers=headers) as response:
                if not stream:
                    return Response(await response.aread(), status_code=response.status_code,
                                    headers={"content-type": response.headers.get("content-type", "application/json")})
                await _check_upstream(response)
                # Heartbeats are SSE events too. Never splice one into an unfinished
                # upstream event (HTTP chunks are NOT guaranteed to be SSE frames).
                lines = []
                async for line in response.aiter_lines():
                    if line:
                        lines.append(line)
                    else:
                        if lines:
                            await queue.put(("chunk", ("\n".join(lines) + "\n\n").encode()))
                            lines.clear()
                if lines:
                    raise HTTPException(502, "Router closed an incomplete SSE event")
    finally:
        if load is not None and not load.done():
            # Cancellation must not abort an engine load or permit a second load
            # to race it. Retain the lock until its bounded background task ends.
            load.add_done_callback(lambda task: _release_after_load(task, lock))
        else:
            if load is not None:
                _background_loads.discard(load)
            lock.release()


@_proxy_app.post("/v1/chat/completions")
@_proxy_app.post("/completion")
async def _proxy_chat(request: Request):
    """Return SSE immediately; heartbeat through queueing, loading AND prefill."""
    import httpx
    from fastapi.responses import StreamingResponse
    body = await request.body()
    try:
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            raise ValueError("Expected a JSON object")
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Expected a JSON request object") from exc
    model = parsed.get("model") or ""
    if not isinstance(model, str):
        raise HTTPException(400, "model must be a string")
    stream = bool(parsed.get("stream"))
    if request.url.path in ("/models/load", "/models/unload"):
        if not model or stream:
            raise HTTPException(400, "Model control requests require a non-empty model and stream=false")
    if not stream:
        task = asyncio.create_task(_chat_exchange(request, body, model, False, None))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=.1)
                if done:
                    return task.result()
                if await request.is_disconnected():
                    from fastapi.responses import Response
                    return Response(status_code=204)
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 502
            raise HTTPException(status, str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(504, "Model load timed out") from exc
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass  # any original request error is propagated above

    async def relay():
        queue = asyncio.Queue(maxsize=16)

        async def produce():
            try:
                await _chat_exchange(request, body, model, True, queue)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status = getattr(exc, "status_code", 502)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if isinstance(exc, TimeoutError):
                    status = 504
                message = str(getattr(exc, "detail", exc)) or "Router request failed"
                await queue.put(("chunk", ("data: " + json.dumps({"error": {
                    "message": message, "type": "server_error", "code": status}}) + "\n\n").encode()))
            await queue.put(("done", None))

        task = asyncio.create_task(produce())
        try:
            while True:
                try:
                    kind, chunk = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_S)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        return
                    yield b": ping\n\n"
                    continue
                if kind == "done":
                    return
                yield chunk
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    return StreamingResponse(relay(), media_type="text/event-stream",
                             headers={"cache-control": "no-cache", "x-accel-buffering": "no"})


# Register fallback last: Starlette selects the first matching route.
_proxy_app.add_api_route("/{path:path}", _proxy_any, methods=["GET", "POST", "DELETE"])


_proxy_lifecycle = threading.RLock()
_PROXY_START_TIMEOUT_S = 10.0


def _proxy_start():
    """Bind before starting the thread so port errors are reported to the caller."""
    global _proxy_server, _proxy_thread, _residency_lock
    import socket
    import uvicorn
    with _proxy_lifecycle:
        if _proxy_thread is not None and _proxy_thread.is_alive():
            if _proxy_server is not None and not _proxy_server.should_exit:
                return
            _proxy_stop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # No SO_REUSEADDR: on Windows it can steal another listener's port.
            sock.bind(("127.0.0.1", int(_settings()["port"])))
            sock.listen(128)
            sock.setblocking(False)
        except OSError as exc:
            sock.close()
            raise RuntimeError(f"Cannot bind tuned proxy: {exc}") from exc
        _residency_lock = asyncio.Lock()  # a new server owns a new event loop
        config = uvicorn.Config(_proxy_app, host="127.0.0.1", port=int(_settings()["port"]),
                                log_level="warning", lifespan="off", timeout_graceful_shutdown=2)
        server = uvicorn.Server(config)
        _proxy_server = server
        errors = []

        def run():
            try:
                server.run(sockets=[sock])
            except BaseException as exc:
                errors.append(exc)
            finally:
                sock.close()

        thread = threading.Thread(target=run, daemon=True, name="llamacpp-tuned-proxy")
        _proxy_thread = thread
        thread.start()
        deadline = time.monotonic() + _PROXY_START_TIMEOUT_S
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                _proxy_stop()
                raise RuntimeError(f"Tuned proxy failed to start: {errors}")
            time.sleep(.02)


def _proxy_stop():
    """Do not return until the public listener and its event loop have closed."""
    global _proxy_server, _proxy_thread
    with _proxy_lifecycle:
        if _proxy_server is not None:
            _proxy_server.should_exit = True
        if _proxy_thread is not None:
            _proxy_thread.join(10)
            if _proxy_thread.is_alive():
                raise RuntimeError("Tuned proxy did not stop")
        _proxy_server = None
        _proxy_thread = None


# -- LAN sharing (SHARE chip) --------------------------------------------
# Forwards this machine's tuned proxy (127.0.0.1:<port>) to the LAN so a different
# Hermes gateway can use these models. Remote requests still funnel through the one
# proxy on 127.0.0.1, so its per-model serialization lock is preserved; this relay
# must NOT point at the router port (port+1). Binding a socket needs no admin; the
# OS firewall (one-time rule) is what admits inbound traffic.
_share_server = None
_share_thread = None
_share_loop = None
_share_lifecycle = threading.Lock()


def _share_allowed(peer_ip: str) -> bool:
    allow = _settings().get("share_allow") or []
    if isinstance(allow, str):
        allow = [allow]
    allow = [str(a).strip() for a in allow if str(a).strip()]
    return not allow or peer_ip in allow


def _share_auth_ok(head: bytes, token: str) -> bool:
    try:
        text = head.decode("latin-1", "replace")
    except Exception:
        return False
    for line in text.split("\r\n")[1:]:
        if not line:
            break
        key, _, value = line.partition(":")
        if key.strip().lower() == "authorization":
            return value.strip() == f"Bearer {token}"
    return False


async def _share_pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _share_handle(reader, writer):
    peer = (writer.get_extra_info("peername") or ("?", 0))[0]
    token = str(_settings().get("share_token") or "")
    if not _share_allowed(peer):
        writer.close()
        return
    target = ("127.0.0.1", int(_settings().get("port", 8080)))
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(*target)
    except Exception:
        writer.close()
        return
    if token:
        # Enforce the bearer token on the first request of a connection. Read only
        # the header block, reject before any body reaches the proxy, then forward
        # everything verbatim (streaming/SSE is unaffected -- this stays a byte pipe).
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            head = b""
        if not head or not _share_auth_ok(head, token):
            upstream_writer.close()
            try:
                writer.write(b"HTTP/1.1 401 Unauthorized\r\ncontent-type: text/plain\r\n"
                             b"content-length: 12\r\nconnection: close\r\n\r\nunauthorized")
                await writer.drain()
            except Exception:
                pass
            writer.close()
            return
        upstream_writer.write(head)
        await upstream_writer.drain()
    await asyncio.gather(_share_pipe(reader, upstream_writer),
                         _share_pipe(upstream_reader, writer))


def _share_start():
    """Bind the share listener before returning so port errors reach the caller."""
    global _share_server, _share_thread, _share_loop
    import socket
    with _share_lifecycle:
        if _share_thread is not None and _share_thread.is_alive():
            return
        bind = str(_settings().get("share_bind") or "0.0.0.0")
        port = int(_settings().get("share_port", 8090))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind, port))
            sock.listen(64)
        except OSError as exc:
            sock.close()
            raise RuntimeError(f"Cannot bind share listener on {bind}:{port}: {exc}") from exc
        loop = asyncio.new_event_loop()
        err: list = []
        ready = threading.Event()

        def run():
            global _share_server
            asyncio.set_event_loop(loop)
            try:
                srv = loop.run_until_complete(asyncio.start_server(_share_handle, sock=sock))
            except Exception as exc:      # noqa: BLE001 - surfaced to the caller
                err.append(exc)
                ready.set()
                return
            _share_server = srv
            ready.set()
            try:
                loop.run_forever()
            finally:
                srv.close()
                try:
                    loop.run_until_complete(srv.wait_closed())
                except Exception:
                    pass
                loop.close()

        _share_loop = loop
        _share_thread = threading.Thread(target=run, daemon=True, name="llamacpp-tuned-share")
        _share_thread.start()
        ready.wait(5)
        if err:
            _share_thread = None
            _share_loop = None
            sock.close()
            raise RuntimeError(f"Cannot start share listener: {err[0]}")


def _share_stop():
    global _share_server, _share_thread, _share_loop
    with _share_lifecycle:
        loop = _share_loop
        thread = _share_thread
        _share_loop = None
        _share_thread = None
        _share_server = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None:
            thread.join(5)


def _spawn():
    global _engine_in_use
    ENGINE_DIR.mkdir(parents=True, exist_ok=True)
    _generate_presets()
    engine = _resolve_engine()
    _engine_in_use = engine
    with open(LOG, "a") as log:
        proc = subprocess.Popen(
            [engine, "--models-preset", str(PRESET), "--models-max", "1",
             "--port", str(_router_port()), "--metrics", "--host", "127.0.0.1"],
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WIN else 0)
    try:
        _attach_watchdog(proc)
        _proxy_start()
        if _settings().get("share"):
            _share_start()
    except BaseException:
        proc.terminate()
        proc.wait(timeout=30)
        raise
    return proc


def _stop_router():
    """Roll back both halves on disable or partial startup failure."""
    global _proc
    proc, _proc = _proc, None
    try:
        _share_stop()
        _proxy_stop()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=30)


def _wait_healthy(timeout_s=180):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _health():
            return True
        if _proc and _proc.poll() is not None:
            return False
        time.sleep(2)
    return False


def _ensure_threads():
    global _sweeper, _sse
    if _sweeper is None or not _sweeper.is_alive():
        _sweeper = threading.Thread(target=_idle_sweeper, daemon=True,
                                    name="llamacpp-tuned-idle")
        _sweeper.start()
    if _sse is None or not _sse.is_alive():
        _sse = threading.Thread(target=_sse_watch, daemon=True,
                                name="llamacpp-tuned-progress")
        _sse.start()


def _read_state():
    global _engine_in_use
    running = _proc is not None and _proc.poll() is None and _health()
    engine = _engine_in_use or _resolve_engine()
    return {"enabled": _proc is not None,
            "running": running,
            "loaded": _loaded_models() if running else [],
            "loading": sorted(_loading) if running else [],
            "progress": _progress_state() if running else {},
            "models": list(_models_status()) if running else [],
            "port": _settings()["port"] if running else None,
            "engine": engine,
            "engine_ready": Path(engine).is_file(),
            "engine_progress": dict(_state),
            "local_guard_fix": _bypass_setting(),
            "idle_unload_s": int(_settings().get("idle_unload_s", 900)),
            "share": bool(_share_thread is not None and _share_thread.is_alive()),
            "share_port": int(_settings().get("share_port", 8090)),
            "share_allow": list(_settings().get("share_allow") or []),
            "share_token_set": bool(str(_settings().get("share_token") or "")),
            "busy": _operation.locked()}


# -- HTTP API -------------------------------------------------------------
@router.get("/status")
def get_status():
    return _read_state()


class ModeRequest(BaseModel):
    enabled: StrictBool


class LoadRequest(BaseModel):
    model: str


class InstallRequest(BaseModel):
    tag: str | None = None


@router.post("/install")
async def install_engine(body: InstallRequest | None = None):
    """Download the llama.cpp engine into HERMES_HOME/runtimes/llamacpp-tuned."""
    if not _operation.acquire(blocking=False):
        raise HTTPException(409, "Another operation is already running.")
    try:
        await asyncio.to_thread(_install_engine,
                                (body.tag if body else None) or PINNED_RELEASE)
        return _read_state()
    except Exception as exc:
        raise HTTPException(502, f"Engine install failed: {exc}")
    finally:
        _operation.release()


@router.post("/load")
async def load_model(body: LoadRequest):
    """Start loading a staged model now (pre-load ahead of the chat request)."""
    global _proc
    if not Path(_resolve_engine()).is_file():
        raise HTTPException(503, "llama-server engine is not installed (POST /install first).")
    if not _operation.acquire(blocking=False):
        raise HTTPException(409, "Another operation is already running.")
    try:
        if not (_proc and _proc.poll() is None):
            _proc = await asyncio.to_thread(_spawn)
            if not await asyncio.to_thread(_wait_healthy):
                tail = LOG.read_text(errors="replace")[-600:] if LOG.exists() else ""
                await asyncio.to_thread(_stop_router)
                raise HTTPException(502, "Tuned router failed to become healthy. " + tail)
        _ensure_threads()
        if body.model not in _loaded_models():
            _loading[body.model] = time.monotonic()

            def _do_load():
                try:
                    _req("/models/load", {"model": body.model}, timeout=1800)
                finally:
                    _loading.pop(body.model, None)

            threading.Thread(target=_do_load, daemon=True).start()
        return _read_state()
    finally:
        _operation.release()


@router.post("/mode")
async def set_mode(body: ModeRequest):
    global _proc
    if body.enabled and not Path(_resolve_engine()).is_file():
        raise HTTPException(503, "llama-server engine is not installed (POST /install first).")
    if not _operation.acquire(blocking=False):
        raise HTTPException(409, "Another mode change is already running.")
    try:
        if body.enabled:
            if not (_proc and _proc.poll() is None):
                _proc = await asyncio.to_thread(_spawn)
                if not await asyncio.to_thread(_wait_healthy):
                    tail = LOG.read_text(errors="replace")[-600:] if LOG.exists() else ""
                    await asyncio.to_thread(_stop_router)
                    raise HTTPException(502, "Tuned router failed to become healthy. " + tail)
            _ensure_threads()
        else:
            await asyncio.to_thread(_stop_router)
        state = _read_state()
        if state["enabled"] != body.enabled:
            raise HTTPException(502, "Read-back did not confirm the requested mode.")
        return state
    finally:
        _operation.release()


class FileGuardRequest(BaseModel):
    enabled: StrictBool


@router.post("/file-guard")
async def set_file_guard(body: FileGuardRequest):
    """Chip toggle for the LOCAL-MODEL guard fix.

    OFF (default) leaves Hermes' read-before-write guard exactly as shipped. ON lets
    the plugin's pre_tool_call hook rebind the guard's snapshot helper -- only while a
    write_file/patch call from a session on one of this router's staged local models is
    executing -- to a version that takes one consistent metadata view and leaves byte
    identity to its sha256. That is the fix for a filesystem where the guard can never
    record a whole-file baseline. Sessions on any other provider (Codex, Copilot,
    OpenRouter, ...) keep the shipped helper.

    The choice persists in settings.json and the hooks pick it up on the next tool
    call, so no gateway restart is involved."""
    _write_settings({GUARD_SETTING: bool(body.enabled)})
    state = _read_state()
    if state["local_guard_fix"] != bool(body.enabled):
        raise HTTPException(502, "Read-back did not confirm the write-guard setting.")
    return state


class IdleUnloadRequest(BaseModel):
    seconds: int  # 0 = never unload; otherwise the idle threshold


@router.post("/idle-unload")
async def set_idle_unload(body: IdleUnloadRequest):
    """Chip dropdown: idle-unload threshold for loaded models.

    0 disables unloading (models stay resident until the gateway dies or they are
    unloaded manually). Any positive value is the idle threshold in seconds; the
    sweeper thread re-reads settings.json every poll_s (60 s), so a change takes
    effect on the running router without a restart. Persisted like file-guard."""
    seconds = int(body.seconds)
    if seconds < 0:
        raise HTTPException(400, "seconds must be >= 0 (0 = never unload)")
    _write_settings({"idle_unload_s": seconds})
    state = _read_state()
    if state["idle_unload_s"] != seconds:
        raise HTTPException(502, "Read-back did not confirm the idle-unload setting.")
    return state


class ShareRequest(BaseModel):
    enabled: StrictBool


@router.post("/share")
async def set_share(body: ShareRequest):
    """Chip toggle: expose the tuned proxy to the LAN for a remote Hermes gateway.

    ON starts a relay listener that forwards to 127.0.0.1:<port> (this machine's
    proxy), so the proxy's per-model lock still serializes local + remote calls.
    Inbound is gated by the OS firewall; share_allow restricts source IPs and
    share_token (optional) requires an Authorization: Bearer header. The choice
    persists in settings.json and is re-applied on the next router start.
    """
    if body.enabled:
        if not _read_state()["enabled"]:
            raise HTTPException(409, "Enable the tuned router (LLM chip) before sharing.")
        if not _operation.acquire(blocking=False):
            raise HTTPException(409, "Another operation is already running.")
        try:
            _write_settings({"share": True})
            _share_start()
        except Exception as exc:
            _write_settings({"share": False})
            _share_stop()
            raise HTTPException(502, f"Cannot start share listener: {exc}")
        finally:
            _operation.release()
    else:
        _write_settings({"share": False})
        _share_stop()
    state = _read_state()
    if state["share"] != bool(body.enabled):
        raise HTTPException(502, "Read-back did not confirm the share setting.")
    return state
