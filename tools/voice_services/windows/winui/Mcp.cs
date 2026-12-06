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
        void Add(string name, string description, object arguments = null, bool read = false, bool creates = false)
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
                    ReadOnlyHint = arguments == null || read,
                    DestructiveHint = arguments != null && !read && !creates,
                    OpenWorldHint = name is "voice_control" or "voice_design"
                }
            });
        }

        Add("voice_status", "이 설치본의 워커 상태, 실행 중인 설정 버전, 부팅 작업 및 로그인 자동 시작 여부를 확인합니다." +
            (Tray.Role == "TTS" ? " voice에는 워커를 시작할 때의 합성 방식, 화자 또는 캐릭터 ID, 새 대사에 적용하는 음높이(반음)와 속도(배속)가 표시됩니다." : ""));
        Add("voice_settings", "저장된 설정 버전과 유효한 설정값을 조회합니다. 경로는 지정 여부만 표시합니다.");
        Add("voice_validate", "현재 설정과 필수 파일을 검사합니다. 워커를 실행하지 않습니다.");
        if (!write) return tools;

        if (Settings.SupportsQwen)
        {
            var id = new { type = "string", pattern = "^[0-9a-f]{32}$" };
            Add("voice_characters", "저장한 한국어 캐릭터를 최신순으로 20개씩 조회합니다. offset은 0부터 시작합니다. 저장한 선택은 voice_settings, 실행 중인 목소리는 voice_status에서 확인하세요.", new
            {
                offset = new { type = "integer", minimum = 0 }
            }, read: true);
            Add("voice_design", "자연어 요청을 한국어 캐릭터 음색과 말투로 풀어 로컬 Qwen VoiceDesign으로 새 후보를 만듭니다. 봇 설정은 유지됩니다. 반환된 id로 같은 연결에서 voice_preview를 반복 조회하세요. 같은 인물의 음높이·속도 수정은 voice_adjust를 쓰세요.", new
            {
                description = new { type = "string", minLength = 1, maxLength = 800,
                    description = "연령대·음색·상대적인 음높이·억양·말끝을 자연어로 묘사하세요. 예를 들어 음침한 꼬마는 변성 전 소년의 가는 음색, 또래보다 살짝 낮은 톤, 조용하고 단조로운 말투로 표현하세요." },
                text = new { type = "string", minLength = 1, maxLength = 200,
                    description = "캐릭터가 읽을 한국어 기준 대사 한두 문장. 사용자가 생략하면 직접 쓰세요. 지시문과 개인정보는 넣지 마세요." }
            }, creates: true);
            Add("voice_adjust", "같은 캐릭터 원본에서 음높이와 속도만 조절해 별도 후보를 저장합니다. 현재 값에서 조금 낮게는 pitch를 약 0.5~1 낮추고 다른 값은 유지하세요. 원본 기준 절댓값입니다. voice_preview로 확인하세요.", new
            {
                source = id,
                pitch = new { type = "number", minimum = -3, maximum = 3, description = "원본 대비 반음. 기본 0." },
                speed = new { type = "number", minimum = 0.8, maximum = 1.2, description = "원본 대비 배속. 기본 1." }
            }, creates: true);
            Add("voice_preview", "generating이면 몇 초 뒤 재조회하세요. ready면 preview_path의 로컬 WAV를 사용자에게 들려주세요. 적용 요청 시 voice_settings로 이전 값과 버전을 읽고 voice_apply로 TTS_BACKEND=qwen-character, TTS_QWEN_CHARACTER=id를 함께 저장하세요. voice_control restart 후 voice_status에서 ready와 버전을 확인하세요. 실패 시 버전이 그대로일 때만 이전 설정을 복원하고 재시작하세요.", new { id }, read: true);
        }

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
                else if (values["TTS_BACKEND"] == "qwen-character") Include("TTS_QWEN_CHARACTER", "HF_HUB_OFFLINE");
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
                case "voice_characters":
                    if (!args["offset"].TryGetInt32(out int offset) || offset < 0) return invalid;
                    var page = Character.List().Skip(offset).Take(21).ToList();
                    return Reply(new { more = page.Count > 20, characters = page.Take(20).Select(c => new
                        { id = c.Id, description = c.Description, pitch = c.Pitch, speed = c.Speed }) });
                case "voice_design":
                    return Reply(Character.Design(args["description"].GetString(), args["text"].GetString()));
                case "voice_adjust":
                    return Reply(Character.Adjust(args["source"].GetString(), args["pitch"].GetDouble(), args["speed"].GetDouble()));
                case "voice_preview":
                    return Reply(Character.Preview(args["id"].GetString()));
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
#if TTS
                        voice = result.Voice is { } v ? new
                        {
                            backend = v.Backend, speaker = v.Speaker, character_id = v.CharacterId,
                            pitch = v.Pitch, speed = v.Speed
                        } : null,
#endif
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
