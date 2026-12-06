using System.Text.Json;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace RedVoiceTray;

internal static class Mcp
{
    private static bool IsPath(string key) =>
        key.EndsWith("_FILE", StringComparison.Ordinal) ||
        key is "STT_MODEL" or "STT_ALTERNATE_MODEL" or "STT_WHISPER_CPP_DIR" or "HF_HOME";

    private static object SettingSchema(string key) => key switch
    {
        "STT_BACKEND" => new { type = "string", @enum = new[] { "faster-whisper", "whisper.cpp" },
            description = "엔진을 바꿀 때 STT_DEVICE도 함께 지정하세요. 기존 모델 경로는 STT_ALTERNATE_MODEL에 보관합니다." },
        "STT_DEVICE" => new { type = "string", @enum = new[] { "cpu", "cuda", "vulkan" },
            description = "vulkan은 Windows x64용 whisper.cpp 확장 STT에서 첫 번째 Vulkan GPU(Vulkan0)를 사용합니다. GPU가 여러 개면 Radeon이 아닐 수 있습니다." },
        "STT_COMPUTE_TYPE" => new { type = "string", @enum = Settings.ComputeTypes.Prepend("").ToArray(),
            description = "faster-whisper 연산 정밀도. 빈 값은 장치 기본값을 사용합니다. Vulkan에서는 복귀용으로만 저장합니다." },
        "STT_MODEL" => new { type = "string", description = "사용할 로컬 모델 폴더(faster-whisper) 또는 GGML 파일(whisper.cpp)" },
        "STT_ALTERNATE_MODEL" => new { type = "string", description = "다른 엔진의 로컬 모델 경로. 엔진 전환 시 STT_MODEL과 교환합니다." },
        "STT_WHISPER_CPP_DIR" => new { type = "string", description = "whisper.dll이 있는 로컬 폴더. Vulkan에는 ggml-vulkan.dll도 필요합니다." },
        _ => new { type = "string", description = IsPath(key) ? "로컬 경로" : key }
    };

    private static List<Tool> Tools(bool write)
    {
        var tools = new List<Tool>();
        void Add(string name, string description, object arguments = null)
        {
            var properties = JsonSerializer.SerializeToElement(arguments ?? new { });
            tools.Add(new Tool
            {
                Name = name,
                Description = description,
                InputSchema = JsonSerializer.SerializeToElement(new
                {
                    type = "object",
                    properties,
                    required = properties.EnumerateObject().Select(p => p.Name),
                    additionalProperties = false
                }),
                Annotations = new ToolAnnotations
                {
                    ReadOnlyHint = arguments == null,
                    DestructiveHint = arguments != null,
                    OpenWorldHint = name == "voice_control"
                }
            });
        }

        Add("voice_status", "이 설치본의 워커 상태, 실행 중인 설정 버전, 부팅 작업 및 로그인 자동 시작 여부를 확인합니다.");
        Add("voice_settings", "저장된 설정 버전과 유효한 설정값을 조회합니다. 경로는 지정 여부만 표시합니다.");
        Add("voice_validate", "현재 설정과 필수 파일을 검사합니다. 워커를 실행하지 않습니다.");
        if (!write) return tools;

        Add("voice_apply", "조회한 설정 버전과 일치하면 지정한 항목만 저장합니다. 인증 정보는 파일 경로로 지정하세요. 워커에 반영하려면 재시작하세요.", new
        {
            expected_revision = new { type = "string", pattern = "^[0-9a-f]{64}$" },
            patch = new
            {
                type = "object",
                minProperties = 1,
                properties = Settings.Keys.ToDictionary(key => key, SettingSchema),
                additionalProperties = false
            }
        });
        Add("voice_control", "워커를 시작, 중지 또는 재시작합니다. 중지와 재시작은 진행 중인 요청을 중단합니다.", new
        {
            action = new { type = "string", @enum = new[] { "start", "stop", "restart" } }
        });
        Add("voice_login", "현재 Windows 계정의 로그인 시 이 트레이의 자동 시작을 설정합니다.", new
        {
            enabled = new { type = "boolean" }
        });
        return tools;
    }

    internal static async Task<int> RunAsync(bool write)
    {
        using var updating = new EventWaitHandle(false, EventResetMode.ManualReset, Tray.UpdatingMcp);
        if (Tray.InstallLocked || updating.WaitOne(0)) return 2;
        var tools = Tools(write);
        var options = new McpServerOptions
        {
            ServerInfo = new Implementation { Name = "RedVoice" + Tray.Role, Version = VoiceReleases.CurrentVersion.ToString() },
            Handlers = new McpServerHandlers
            {
                ListToolsHandler = (_, _) => ValueTask.FromResult(new ListToolsResult { Tools = tools }),
                CallToolHandler = (request, cancel) => CallAsync(tools, request.Params, cancel)
            }
        };
        await using var server = McpServer.Create(new StdioServerTransport(options), options);
        using var stop = new CancellationTokenSource();
        var wait = ThreadPool.RegisterWaitForSingleObject(updating, (_, _) =>
        {
            try { stop.Cancel(); } catch (ObjectDisposedException) { }
        }, null, Timeout.Infinite, true);
        try { await server.RunAsync(stop.Token); }
        catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
        finally { wait.Unregister(null); }
        return 0;
    }

    private static CallToolResult Reply(object data, bool error = false) => new()
    {
        IsError = error,
        Content = [new TextContentBlock { Text = JsonSerializer.Serialize(data) }]
    };

    private static CallToolResult SettingsReply()
    {
        var snapshot = Settings.Read();
        var paths = snapshot.Values.Where(p => IsPath(p.Key)).ToDictionary(p => p.Key, p => p.Value.Length > 0);
        Dictionary<string, string> values = null;
        try
        {
            Settings.Validate(snapshot);
            // 비활성 엔진의 미검증 값과 경로는 전달하지 않는다.
            values = new() { ["VOICE_HOST"] = Settings.BindAddress(snapshot.Values["VOICE_HOST"]).ToString() };
            void Include(params string[] keys)
            {
                foreach (string key in keys) values[key] = snapshot.Values[key];
            }
            Include("VOICE_PORT");
            if (snapshot.Values.ContainsKey("STT_BACKEND"))
            {
                Include("STT_BACKEND", "STT_DEVICE", "STT_CPU_THREADS", "STT_MAX_CONCURRENCY", "STT_MAX_SECONDS");
                if (values["STT_BACKEND"] == "faster-whisper") Include("STT_COMPUTE_TYPE");
            }
            else
            {
                Include("TTS_BACKEND", "TTS_TIMEOUT_SECONDS", "TTS_MAX_REQUESTS_PER_MINUTE");
                if (values["TTS_BACKEND"] == "clova") Include("CLOVA_SPEAKER");
                else if (values["TTS_BACKEND"] == "piper") Include("TTS_PIPER_SPEAKER");
                else Include("TTS_QWEN_SPEAKER", "HF_HUB_OFFLINE");
            }
        }
        catch (SetupError) { values = null; }
        return Reply(new { role = Tray.Role, revision = snapshot.Revision, valid = values != null, values, paths });
    }

    private static async ValueTask<CallToolResult> CallAsync(List<Tool> tools, CallToolRequestParams request,
        CancellationToken cancel)
    {
        cancel.ThrowIfCancellationRequested();
        var invalid = Reply(new { message = "허용된 도구와 인수를 확인하세요." }, true);
        // 목록에 등록된 도구만 실행한다. 조회 전용 세션에서는 변경 도구의 직접 호출도 차단한다.
        var tool = tools.Find(t => t.Name == request.Name);
        if (tool == null) return invalid;
        var args = request.Arguments ?? new Dictionary<string, JsonElement>();
        var required = tool.InputSchema.GetProperty("required");
        if (args.Count != required.GetArrayLength() || required.EnumerateArray().Any(k => !args.ContainsKey(k.GetString())))
            return invalid;

        try
        {
            switch (tool.Name)
            {
                case "voice_settings":
                    return SettingsReply();
                case "voice_validate":
                    var snapshot = Settings.Read();
                    Settings.Validate(snapshot);
                    return Reply(new { valid = true, revision = snapshot.Revision });
                case "voice_apply":
                    string expected = args["expected_revision"].GetString();
                    var patch = new Dictionary<string, string>();
                    foreach (var field in args["patch"].EnumerateObject())
                    {
                        if (field.Value.ValueKind != JsonValueKind.String || !patch.TryAdd(field.Name, field.Value.GetString()))
                            return invalid;
                    }
                    if (patch.Count == 0) return invalid;
                    return Reply(new { revision = Settings.Apply(expected, patch).Revision });
                case "voice_login":
                    Tray.SetLogin(args["enabled"].GetBoolean());
                    return Reply(new { login = Tray.StartsAtLogin() });
                case "voice_control":
                case "voice_status":
                    string action = tool.Name == "voice_status" ? "status" : args["action"].GetString();
                    if (tool.Name == "voice_control" && action is not ("start" or "stop" or "restart")) return invalid;
                    var result = await Tray.Command(action);
                    return Reply(new
                    {
                        role = Tray.Role,
                        state = result.State,
                        message = result.Message,
                        revision = result.Revision,
                        scheduled = Tray.Scheduled,
                        login = Tray.StartsAtLogin()
                    }, action != "status" && !result.Success);
                default:
                    return invalid;
            }
        }
        catch (SetupError e) { return Reply(new { message = e.Message }, true); }
        catch (InvalidOperationException) { return invalid; }
        catch (Exception) { return Reply(new { message = "설정 파일과 실행 권한을 확인하세요." }, true); }
    }
}
