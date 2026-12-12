using System.Buffers.Binary;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Net.Http.Headers;

namespace RedVoice.Worker;

internal static class Endpoints
{
    internal const string Pcm = "application/vnd.redvoice.pcm-v1";

    internal static void Authorize(WebApplication app, string secret)
    {
        byte[] expected = Encoding.ASCII.GetBytes(secret);
        app.Use(async (context, next) =>
        {
            context.Response.Headers.CacheControl = "no-store";
            var auth = context.Request.Headers.Authorization;
            if (auth.Count != 1 || auth[0] is not string value || !value.StartsWith("Bearer ", StringComparison.OrdinalIgnoreCase) ||
                !CryptographicOperations.FixedTimeEquals(expected, Encoding.UTF8.GetBytes(value[7..].TrimStart(' '))))
            {
                context.Response.Headers.WWWAuthenticate = "Bearer";
                context.Response.StatusCode = 401;
                return;
            }
            try { await next(context); }
            catch (Exception ex)
            {
                // 이미 전송을 시작한 PCM 뒤에는 오류 본문이나 정상 종료 블록을 덧붙이지 않는다.
                if (context.Response.HasStarted || context.RequestAborted.IsCancellationRequested) context.Abort();
                else context.Response.StatusCode = ex switch
                {
                    Microsoft.AspNetCore.Http.BadHttpRequestException bad => bad.StatusCode,
                    OperationCanceledException => 408,
                    _ => 500
                };
            }
        });
    }

    private static bool Media(HttpRequest request, string type) =>
        request.Headers.ContentType.Count == 1 &&
        MediaTypeHeaderValue.TryParse(request.ContentType, out var content) &&
        string.Equals(content.MediaType.Value, type, StringComparison.OrdinalIgnoreCase) &&
        (request.Headers.ContentEncoding.Count == 0 ||
         string.Equals(request.Headers.ContentEncoding.ToString(), "identity", StringComparison.OrdinalIgnoreCase));

    private static async Task<byte[]> BodyAsync(HttpRequest request, int seconds)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(request.HttpContext.RequestAborted);
        timeout.CancelAfter(TimeSpan.FromSeconds(seconds));
        using var body = new MemoryStream();
        await request.Body.CopyToAsync(body, timeout.Token);
        return body.ToArray();
    }

    internal static void Recognition(WebApplication app, int maxSeconds, int capacity,
        Func<byte[], string> transcribe, Func<string?> ticket, Action<string?, int, string> record)
    {
        var slots = new SemaphoreSlim(capacity, capacity);
        var model = new SemaphoreSlim(1, 1);
        app.MapGet("/health", () => Results.Json(new { status = "ok", transcription = "redvoice-v2" }));
        app.MapPost("/transcribe", (Func<HttpContext, Task<IResult>>)(ctx => Listen(ctx, false)));
        app.MapPost("/v2/transcribe", (Func<HttpContext, Task<IResult>>)(ctx => Listen(ctx, true)));

        async Task<IResult> Listen(HttpContext context, bool v2)
        {
            var request = context.Request;
            var flags = request.Headers["X-RedVoice-Record"];
            if (v2 && (flags.Count > 1 || flags.Count == 1 && flags[0] is not ("0" or "1")))
                return Results.BadRequest();
            if (!Media(request, v2 ? "application/vnd.redvoice.wav-v2" : "audio/wav"))
                return Results.StatusCode(415);
            if (request.ContentLength > maxSeconds * 32000 + 65536) return Results.StatusCode(413);
            if (!slots.Wait(0))
            {
                context.Response.Headers.RetryAfter = "1";
                return Results.StatusCode(503);
            }
            try
            {
                string? consent = v2 && flags.Count == 1 && flags[0] == "1" ? ticket() : null;
                byte[] pcm;
                try { pcm = Wave.Decode(await BodyAsync(request, 30), 16000, maxSeconds).ToArray(); }
                catch (InvalidDataException) { return Results.BadRequest(); }
                catch (AudioTooLongException) { return Results.StatusCode(413); }

                // 대기 중인 발화는 연결 종료 시 건너뛴다. 시작한 추론은 모델을 반납하기 전에 마친다.
                await model.WaitAsync(context.RequestAborted);
                string text;
                try { text = await Task.Run(() => transcribe(pcm), context.RequestAborted); }
                finally { model.Release(); }
                context.RequestAborted.ThrowIfCancellationRequested();
                if (consent != null) record(consent, pcm.Length, text);
                return Results.Json(new { text });
            }
            finally { slots.Release(); }
        }
    }

    internal delegate Task StreamVoice(string text, string tone,
        Func<ReadOnlyMemory<byte>, CancellationToken, Task> write, CancellationToken token);

    internal static void Speech(WebApplication app, int limit, TimeSpan timeout,
        Func<string, string, CancellationToken, Task<byte[]>> synthesize, StreamVoice? stream)
    {
        var slot = new SemaphoreSlim(1, 1);
        var calls = new Queue<long>();
        app.MapGet("/health", () => Results.Json(new { status = "ok" }));
        app.MapPost("/synthesize", Handle);

        async Task Handle(HttpContext context)
        {
            var request = context.Request;
            var response = context.Response;
            if (!Media(request, "application/json")) { response.StatusCode = 415; return; }
            string? text = null, tone = null;
            try
            {
                using var json = JsonDocument.Parse(await BodyAsync(request, 10));
                var root = json.RootElement;
                if (root.ValueKind != JsonValueKind.Object || root.EnumerateObject().Count() != 2 ||
                    !root.TryGetProperty("text", out var message) || !root.TryGetProperty("tone", out var style))
                    throw new JsonException();
                text = message.GetString()?.Trim();
                tone = style.GetString();
                if (string.IsNullOrEmpty(text) || text.Contains('\0') || text.EnumerateRunes().Count() > 200 ||
                    tone is not ("neutral" or "happy" or "sad" or "angry")) throw new JsonException();
            }
            catch (Exception error) when (error is JsonException or InvalidOperationException)
            {
                response.StatusCode = 400;
                return;
            }
            if (!slot.Wait(0))
            {
                response.Headers.RetryAfter = "1";
                response.StatusCode = 429;
                return;
            }
            bool ownsSlot = true;
            void FinishInference()
            {
                ownsSlot = false;
                slot.Release();
            }
            try
            {
                long now = Environment.TickCount64;
                while (calls.TryPeek(out var time) && now - time >= 60000) calls.Dequeue();
                if (calls.Count >= limit)
                {
                    response.Headers.RetryAfter = ((calls.Peek() + 60999 - now) / 1000).ToString();
                    response.StatusCode = 429;
                    return;
                }
                calls.Enqueue(now);
                using var timer = CancellationTokenSource.CreateLinkedTokenSource(context.RequestAborted);
                timer.CancelAfter(timeout);
                var token = timer.Token;
                bool progressive = stream != null && request.GetTypedHeaders().Accept?.Any(
                    type => type.MediaType.Equals(Pcm, StringComparison.OrdinalIgnoreCase) && type.Quality != 0) == true;
                if (progressive)
                {
                    response.ContentType = Pcm;
                    int audio = 0, total = 4;
                    await stream!(text, tone, async (block, cancel) =>
                    {
                        if (block.Length is 0 or > 65536 || block.Length % 2 != 0 ||
                            (audio += block.Length) > 120 * 48000 || (total += block.Length + 4) > 8 * 1024 * 1024)
                            throw new InvalidDataException();
                        var header = new byte[4];
                        BinaryPrimitives.WriteInt32BigEndian(header, block.Length);
                        await response.Body.WriteAsync(header, cancel);
                        await response.Body.WriteAsync(block, cancel);
                    }, token);
                    if (audio == 0) throw new InvalidDataException();
                    FinishInference();
                    await response.Body.WriteAsync(new byte[4], token);
                }
                else
                {
                    var wav = await synthesize(text, tone, token);
                    token.ThrowIfCancellationRequested();
                    FinishInference();
                    response.ContentType = "audio/wav";
                    response.ContentLength = wav.Length;
                    await response.Body.WriteAsync(wav, token);
                }
            }
            catch (Exception error)
            {
                if (response.HasStarted || context.RequestAborted.IsCancellationRequested) context.Abort();
                else
                {
                    response.Clear();
                    response.Headers.CacheControl = "no-store";
                    response.StatusCode = error switch
                    {
                        OperationCanceledException => 504,
                        ArgumentException => 400,
                        HttpRequestException { StatusCode: System.Net.HttpStatusCode.TooManyRequests
                            or System.Net.HttpStatusCode.ServiceUnavailable } => 503,
                        _ => 502
                    };
                }
            }
            finally { if (ownsSlot) slot.Release(); }
        }
    }
}
