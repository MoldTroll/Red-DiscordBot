#include <windows.h>
#include <whisper.h>

#include <algorithm>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <string>
#include <string_view>
#include <vector>

namespace {
// stt_open_v2의 기존 장치 번호 0과 1은 이전 워커와 호환된다.
enum Device { cpu = 0, cuda = 1, vulkan = 2 };

struct BackendStatus {
    const char *gpu = nullptr;
    bool gpu_weights = false;
    bool gpu_backend = false;
    bool failed = false;
};

// b5454에는 컨텍스트가 사용 중인 백엔드를 조회하는 공개 API가 없다.
// 호출한 스레드에서 실제 가중치 할당과 백엔드 오류의 판정값만 보관한다.
thread_local BackendStatus status;

void discard_log(ggml_log_level level, const char *message, void *) {
    if (level == GGML_LOG_LEVEL_ERROR ||
        std::strstr(message, ": WARN no tensors loaded from model file - assuming empty model for testing\n")) {
        status.failed = true;
    }
    if (!status.gpu) return;
    char name[32];
    float size_mb = 0;
    if (sscanf_s(message, "whisper_model_load: %31s total size = %f", name, 32u, &size_mb) == 2 &&
        std::strcmp(name, status.gpu) == 0 && size_mb > 0) {
        status.gpu_weights = true;
    } else if (sscanf_s(message, "whisper_backend_init_gpu: using %31s", name, 32u) == 1) {
        if (std::strcmp(name, status.gpu) == 0) status.gpu_backend = true;
        else status.failed = true;
    }
}

bool pinned_vulkan_build() {
#if defined(_M_X64)
    // 소스 빌드의 -dev 버전만으로는 구조체 ABI를 구분할 수 없다.
    // 기존 CPU·CUDA 배포본에는 심볼 의존성을 추가하지 않는다.
    const HMODULE base = GetModuleHandleW(L"ggml-base.dll");
    if (!base) return false;
    const auto commit = reinterpret_cast<decltype(&ggml_commit)>(GetProcAddress(base, "ggml_commit"));
    const char *id = commit ? commit() : nullptr;
    if (!id) return false;
    const std::string_view hash(id);
    constexpr std::string_view pinned("d1be6fde11ac6e0407606b4e42fe72d34add8037");
    return hash.size() >= 7 && pinned.substr(0, hash.size()) == hash;
#else
    return false;
#endif
}

bool load_backends(int device, const char *gpu) {
    const std::string_view version(whisper_version());
    if (version != "1.9.5" && !(device == vulkan && version == "1.9.5-dev")) return false;
    if (device == vulkan && !pinned_vulkan_build()) return false;
    size_t path_length = 0;
    if (getenv_s(&path_length, nullptr, 0, "GGML_BACKEND_PATH") != 0 || path_length != 0) {
        return false;
    }
    // ggml이 플러그인을 LoadLibraryW로 열 때도 시스템과 등록한 DLL 폴더만 사용한다.
    if (!SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32 | LOAD_LIBRARY_SEARCH_USER_DIRS)) {
        return false;
    }
    HMODULE whisper = GetModuleHandleW(L"whisper.dll");
    if (!whisper) return false;
    std::wstring path(32768, L'\0');
    const DWORD length = GetModuleFileNameW(whisper, path.data(), static_cast<DWORD>(path.size()));
    if (!length || length >= path.size()) return false;
    path.resize(length);
    const auto directory = std::filesystem::path(path).parent_path().u8string();
    whisper_log_set(discard_log, nullptr);
    ggml_backend_load_all_from_path(directory.c_str());
    return ggml_backend_dev_by_type(GGML_BACKEND_DEVICE_TYPE_CPU) &&
           (!gpu || ggml_backend_dev_by_name(gpu));
}

struct Session {
    std::unique_ptr<whisper_context, decltype(&whisper_free)> context{nullptr, whisper_free};
    std::unique_ptr<whisper_vad_context, decltype(&whisper_vad_free)> vad{nullptr, whisper_vad_free};
    whisper_full_params params = whisper_full_default_params(WHISPER_SAMPLING_GREEDY);
    whisper_vad_params vad_params = whisper_vad_default_params();
    std::string text;
};

template<typename Context, typename Params>
Context *load_model(const wchar_t *path, Params params,
                    Context *(*init)(whisper_model_loader *, Params), void (*release)(Context *)) {
    struct ModelFile {
        std::ifstream stream;
        size_t missing_words = 0;
        bool incomplete = false;
    } file{std::ifstream(std::filesystem::path(path), std::ios::binary)};
    if (!file.stream) return nullptr;
    whisper_model_loader loader{};
    loader.context = &file;
    loader.read = [](void *ctx, void *output, size_t size) -> size_t {
        auto &input = *static_cast<ModelFile *>(ctx);
        input.stream.read(static_cast<char *>(output), size);
        const size_t count = static_cast<size_t>(input.stream.gcount());
        // b5454는 다음 텐서 헤더의 정수 세 개를 먼저 읽은 뒤 EOF를 확인한다.
        // 그 외의 짧은 읽기는 마지막 가중치가 잘린 경우까지 포함해 거부한다.
        if (count < size) {
            std::memset(static_cast<char *>(output) + count, 0, size - count);
            if (!count && size == sizeof(int32_t)) ++input.missing_words;
            else input.incomplete = true;
        }
        return count;
    };
    loader.eof = [](void *ctx) { return static_cast<ModelFile *>(ctx)->stream.eof(); };
    loader.close = [](void *ctx) { static_cast<ModelFile *>(ctx)->stream.close(); };
    auto *context = init(&loader, params);
    if (context && (file.incomplete || file.missing_words != 3)) {
        release(context);
        return nullptr;
    }
    return context;
}

int speech_segments(Session &session, const std::vector<float> &audio) {
    // 이 API는 요청마다 LSTM 상태를 초기화한다. VAD 가중치는 세션이 끝날 때까지 재사용한다.
    std::unique_ptr<whisper_vad_segments, decltype(&whisper_vad_free_segments)> segments(
        whisper_vad_segments_from_samples(session.vad.get(), session.vad_params,
                                          audio.data(), static_cast<int>(audio.size())),
        whisper_vad_free_segments);
    return segments && !status.failed ? whisper_vad_segments_n_segments(segments.get()) : -1;
}
}

extern "C" __declspec(dllexport) void *stt_open_v2(
        const wchar_t *path, const wchar_t *vad_path, int device, int threads) noexcept {
    try {
        if (!path || !vad_path || device < cpu || device > vulkan || threads < 1) return nullptr;
        const char *gpu = device == vulkan ? "Vulkan0" : device == cuda ? "CUDA0" : nullptr;
        if (!load_backends(device, gpu)) return nullptr;
        auto session = std::make_unique<Session>();
        status = {gpu};
        auto model_params = whisper_context_default_params();
        model_params.use_gpu = gpu != nullptr;
        model_params.gpu_device = 0;
        session->context.reset(load_model(path, model_params, whisper_init_with_params, whisper_free));
        if (!session->context || !whisper_is_multilingual(session->context.get()) || status.failed ||
            (gpu && !(status.gpu_weights && status.gpu_backend))) return nullptr;
        auto vad_params = whisper_vad_default_context_params();
        vad_params.use_gpu = false;
        vad_params.n_threads = threads;
        session->vad.reset(load_model(vad_path, vad_params, whisper_vad_init_with_params, whisper_vad_free));
        if (!session->vad || status.failed) return nullptr;

        auto &params = session->params;
        params.language = "ko";
        params.translate = false;
        params.no_context = true;
        params.n_threads = threads;
        params.greedy.best_of = 1;
        params.temperature_inc = 0;
        params.debug_mode = false;
        params.print_progress = false;
        params.print_realtime = false;
        params.print_special = false;
        params.print_timestamps = false;

        // 서비스가 준비 상태가 되기 전에 같은 컨텍스트의 인코더와 디코더를 실행한다.
        auto probe = params;
        probe.single_segment = true;
        probe.max_tokens = 1;
        std::vector<float> silence(WHISPER_SAMPLE_RATE);
        if (speech_segments(*session, silence) != 0 ||
            whisper_full(session->context.get(), probe, silence.data(), WHISPER_SAMPLE_RATE) || status.failed) {
            return nullptr;
        }
        return session.release();
    } catch (...) {
        return nullptr;
    }
}

extern "C" __declspec(dllexport) const char *stt_transcribe(
        void *handle, const int16_t *pcm, size_t count) noexcept {
    try {
        if (!handle || !pcm || count == 0 || count > INT_MAX) return nullptr;
        auto &session = *static_cast<Session *>(handle);
        std::vector<float> audio(count);
        std::transform(pcm, pcm + count, audio.begin(), [](int16_t sample) { return sample / 32768.0f; });
        status = {};
        session.text.clear();
        const int segments = speech_segments(session, audio);
        if (segments < 0) return nullptr;
        if (segments == 0) return session.text.c_str();
        auto *ctx = session.context.get();
        if (whisper_full(ctx, session.params, audio.data(), static_cast<int>(count)) || status.failed) return nullptr;
        for (int i = 0; i < whisper_full_n_segments(ctx); ++i) {
            const char *segment = whisper_full_get_segment_text(ctx, i);
            segment += std::strspn(segment, " \r\n\t");
            if (!*segment) continue;
            if (!session.text.empty()) session.text += ' ';
            session.text += segment;
        }
        return session.text.c_str();
    } catch (...) {
        return nullptr;
    }
}

extern "C" __declspec(dllexport) void stt_close(void *handle) noexcept {
    delete static_cast<Session *>(handle);
}
