#nullable enable
using System.Security.Cryptography;

namespace RedVoice.Worker;

internal static class QwenModels
{
    internal static readonly string[] Speakers =
        ["Sohee", "Vivian", "Serena", "Uncle_Fu", "Dylan", "Eric", "Ryan", "Aiden", "Ono_Anna"];

    // Prepare-Qwen.ps1과 같은 리비전의 GGUF만 연다. 설정 화면에서는 파일 전체를 읽지 않는다.
    internal sealed record Model(string Path, long Length, string Hash)
    {
        internal void Check()
        {
            var file = new FileInfo(Path);
            if (!file.Exists || file.Length != Length || file.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new InvalidDataException($"Prepare-Qwen.ps1로 {file.Name} 파일을 준비하세요.");
        }

        internal FileStream OpenVerified()
        {
            Check();
            var stream = File.Open(Path, FileMode.Open, FileAccess.Read, FileShare.Read);
            try
            {
                if (stream.Length != Length || !SHA256.HashData(stream).AsSpan().SequenceEqual(Convert.FromHexString(Hash)))
                    throw new InvalidDataException("Qwen 모델의 SHA-256이 일치하지 않습니다.");
                return stream;
            }
            catch
            {
                stream.Dispose();
                throw;
            }
        }
    }

    internal static (Model Talker, Model Codec) Resolve(string backend, string? cacheRoot)
    {
        if (string.IsNullOrEmpty(cacheRoot))
            cacheRoot = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".cache", "huggingface");
        string directory = Path.GetFullPath(Path.Combine(cacheRoot, "redvoice", "qwen-1.7b-gguf"));
        Model Talker(string kind, long size, string hash) =>
            new(Path.Combine(directory, $"qwen-talker-1.7b-{kind}-Q8_0.gguf"), size, hash);

        var talker = backend switch
        {
            "qwen" => Talker("customvoice", 2042834304, "cab2cff67a0a557310febe558dc83076b28ed790e491867eb2751759f4cd89fa"),
            "qwen-character" => Talker("base", 2079448256, "4b9a33a236908dd9435a42f7a396e38038329d053b704342a6413c08544c4fda"),
            "qwen-design" => Talker("voicedesign", 2042833824, "575610ab1ddcca4dca6bd9a64bcd859d93bbad8764f9cab24e1dbc0c51f62276"),
            _ => throw new InvalidDataException("Qwen 모델 종류를 확인하세요.")
        };
        var codec = new Model(Path.Combine(directory, "qwen-tokenizer-12hz-BF16.gguf"), 358980384,
            "cc04d7352ff4cb339435cdccf59cf38e6e92f3cf789bc94a6a1b467093bafa18");
        return (talker, codec);
    }

    internal static void Validate(string backend, string? speaker, string? cacheRoot)
    {
        if (backend == "qwen" && !Speakers.Contains(speaker))
            throw new InvalidDataException("Qwen3-TTS 기본 화자를 선택하세요.");
        var (talker, codec) = Resolve(backend, cacheRoot);
        talker.Check();
        codec.Check();
    }
}
