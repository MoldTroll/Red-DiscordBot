"""같은 프로세스에서 whisper.cpp 모델 하나를 열고 메모리의 PCM을 전사한다."""

from __future__ import annotations

import ctypes
import os
import threading
from pathlib import Path


# LOAD_LIBRARY_SEARCH_USER_DIRS와 LOAD_LIBRARY_SEARCH_SYSTEM32만 허용한다.
DLL_SEARCH_FLAGS = 0x0400 | 0x0800
# stt_open_v2의 기존 CPU·CUDA 번호를 유지한다. 이전 어댑터는 2를 거부한다.
DEVICE_IDS = {"cpu": 0, "cuda": 1, "vulkan": 2}


class WhisperCppTranscriber:
    def __init__(
        self, bridge: Path, runtime: Path, model: Path, device: str, cpu_threads: int
    ) -> None:
        if os.name != "nt":
            raise ValueError("The whisper.cpp backend requires Windows")
        if device not in DEVICE_IDS:
            raise ValueError("Unsupported whisper.cpp device")
        # 워커의 네이티브 런타임이 JIT 캐시나 진단 파일을 열기 전에 설정한다.
        if device == "cuda":
            os.environ["CUDA_CACHE_DISABLE"] = "1"
            for name in (
                "CUBLAS_LOGINFO_DBG",
                "CUBLAS_LOGWARN_DBG",
                "CUBLAS_LOGERR_DBG",
                "CUBLAS_LOGDEST_DBG",
                "CUBLASLT_LOG_LEVEL",
                "CUBLASLT_LOG_MASK",
                "CUBLASLT_LOG_FILE",
            ):
                os.environ.pop(name, None)
        elif device == "vulkan":
            for name in (
                "GGML_VK_DEBUG_MARKERS",
                "GGML_VK_PERF_LOGGER",
                "GGML_VK_PERF_LOGGER_CONCURRENT",
                "GGML_VK_PERF_LOGGER_FREQUENCY",
                "GGML_VK_SYNC_LOGGER",
                "GGML_VK_MEMORY_LOGGER",
            ):
                os.environ.pop(name, None)
        os.environ.pop("GGML_SCHED_DEBUG", None)
        os.environ.pop("GGML_SCHED_DEBUG_REALLOC", None)
        self._lock = threading.Lock()
        try:
            self._dll_directory = os.add_dll_directory(runtime)
        except OSError:
            raise RuntimeError("Cannot register the whisper.cpp runtime directory") from None
        try:
            # 어댑터가 참조할 런타임 DLL을 지정한 디렉터리에서 먼저 로드한다.
            self._whisper = ctypes.CDLL(str(runtime / "whisper.dll"), winmode=DLL_SEARCH_FLAGS)
            self._dll = ctypes.CDLL(str(bridge), winmode=DLL_SEARCH_FLAGS)
            self._dll.stt_open_v2.argtypes = (
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
                ctypes.c_int,
            )
            self._dll.stt_open_v2.restype = ctypes.c_void_p
            self._dll.stt_transcribe.argtypes = (
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_size_t,
            )
            self._dll.stt_transcribe.restype = ctypes.c_char_p
            self._dll.stt_close.argtypes = (ctypes.c_void_p,)
            self._dll.stt_close.restype = None
            vad_model = bridge.with_name("ggml-silero-v6.2.0.bin")
            self._handle = self._dll.stt_open_v2(
                str(model), str(vad_model), DEVICE_IDS[device], cpu_threads
            )
        except (OSError, AttributeError):
            self._dll_directory.close()
            raise RuntimeError(
                "Cannot load the pinned whisper.cpp bridge or its dependencies"
            ) from None
        if not self._handle:
            self._dll_directory.close()
            raise RuntimeError(f"whisper.cpp model initialization or {device} warm-up failed")

    def __call__(self, pcm: bytes) -> str:
        samples = (ctypes.c_int16 * (len(pcm) // 2)).from_buffer_copy(pcm)
        with self._lock:
            if not self._handle:
                raise RuntimeError("whisper.cpp is closed")
            result = self._dll.stt_transcribe(self._handle, samples, len(samples))
            if result is None:
                raise RuntimeError("whisper.cpp inference failed")
            return result.decode("utf-8").strip()

    def close(self) -> None:
        # 종료 중 취소된 HTTP 요청의 추론 스레드도 모델 사용을 끝낼 때까지 기다린다.
        with self._lock:
            if self._handle:
                self._dll.stt_close(self._handle)
                self._handle = None
                self._dll_directory.close()
