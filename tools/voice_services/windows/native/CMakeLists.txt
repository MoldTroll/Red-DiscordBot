cmake_minimum_required(VERSION 3.21)
project(RedVoiceWhisper LANGUAGES CXX)

if(NOT MSVC OR NOT CMAKE_VS_PLATFORM_NAME MATCHES "^(x64|ARM64)$")
    message(FATAL_ERROR "Use a Visual Studio x64 or ARM64 generator")
endif()

# 배포 ZIP에는 SDK가 없으므로 같은 커밋의 헤더를 해시로 고정하고 빌드 폴더에만 보관한다.
set(upstream "https://raw.githubusercontent.com/ggml-org/whisper.cpp/d1be6fde11ac6e0407606b4e42fe72d34add8037")
set(headers "${CMAKE_CURRENT_BINARY_DIR}/include")
file(MAKE_DIRECTORY "${headers}")
function(fetch_header path digest)
    get_filename_component(name "${path}" NAME)
    file(DOWNLOAD "${upstream}/${path}" "${headers}/${name}" EXPECTED_HASH "SHA256=${digest}" TLS_VERIFY ON TIMEOUT 60)
endfunction()
fetch_header(include/whisper.h a7d19f7feb5be52426628ff07e0602de28a30dc4312d0d0603e1e536753f76dd)
fetch_header(ggml/include/ggml.h 12ee71f99db7db9b353bc02b1fbb57c344ee17c01ac5fb7952b41a637a747ea9)
fetch_header(ggml/include/ggml-cpu.h 316279e004cdeb8e6ef78599acb602bf79a8abdf897fed9fd1914808c1518c6e)
fetch_header(ggml/include/ggml-backend.h 5791edae1fb7622027621d15bc7a160198bd3b75ed8f96d06cb7b85e2b873756)
fetch_header(ggml/include/ggml-alloc.h d114067f9099c4a0e2bbc0625c676d4894d9cf0ea27168ee072c7de0e71bb51d)

add_library(RedVoiceWhisper SHARED bridge.cpp)
target_compile_features(RedVoiceWhisper PRIVATE cxx_std_17)
target_compile_definitions(RedVoiceWhisper PRIVATE WHISPER_SHARED GGML_SHARED WIN32_LEAN_AND_MEAN NOMINMAX)
target_compile_options(RedVoiceWhisper PRIVATE /utf-8 /W4)
target_link_options(RedVoiceWhisper PRIVATE /PDBALTPATH:%_PDB%)
target_include_directories(RedVoiceWhisper SYSTEM PRIVATE "${headers}")

# 공식 DLL의 공개 심볼만 참조하는 임포트 라이브러리를 대상 아키텍처로 만든다.
foreach(dll whisper ggml)
    set(lib "${CMAKE_CURRENT_BINARY_DIR}/${dll}.lib")
    add_custom_command(OUTPUT "${lib}"
        COMMAND "${CMAKE_AR}" /nologo "/machine:${CMAKE_VS_PLATFORM_NAME}"
                "/def:${CMAKE_CURRENT_SOURCE_DIR}/${dll}.def" "/out:${lib}"
        DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/${dll}.def"
        VERBATIM)
    target_sources(RedVoiceWhisper PRIVATE "${lib}")
    target_link_libraries(RedVoiceWhisper PRIVATE "${lib}")
endforeach()
