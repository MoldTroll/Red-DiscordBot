#nullable enable
using System.Security.Cryptography;

namespace RedVoice.Worker;

internal static class PiperModels
{
    internal static readonly string[] Speakers = ["nangdok", "seungwoo", "joyjjang", "seungchul", "소라", "지우"];
    internal static readonly Asset Model = new("piper-plus.onnx", 85556919,
        "763e9be8d923dbd0cb976f687d8cde1d399bd5d3876601562ea457fc89bebbf0");
    internal static readonly Asset Config = new("piper-plus.onnx.json", 14911,
        "8abb714b26c23c11bea41e06f1a792c16a314dc6353141638bd87c87fbf9858e");
    internal static readonly Asset Resonance = new("emotion/emotion_resonance.json", 56744,
        "3ef573bca8548cacaf9930bc58cde32fd9eeb92a20f682d57bb837fb69645095");

    internal sealed record Asset(string Name, int Length, string Hash)
    {
        internal string Check(string directory)
        {
            var file = new FileInfo(Path.Combine(directory, Name));
            if (!file.Exists || file.Length != Length || file.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new InvalidDataException($"Prepare-Piper.ps1로 {Name} 파일을 준비하세요.");
            return file.FullName;
        }

        internal void Verify(byte[] data)
        {
            if (data.Length != Length || !SHA256.HashData(data).AsSpan().SequenceEqual(Convert.FromHexString(Hash)))
                throw new InvalidDataException($"Piper Plus 파일 검증 실패 ({Name})");
        }

        internal byte[] Read(string directory)
        {
            using var stream = File.OpenRead(Check(directory));
            if (stream.Length != Length) throw new InvalidDataException();
            var bytes = new byte[Length];
            stream.ReadExactly(bytes);
            Verify(bytes);
            return bytes;
        }
    }

    internal static void Validate(string directory, string? speaker)
    {
        if (!Speakers.Contains(speaker)) throw new ArgumentException("Piper Plus 한국어 화자를 선택하세요.");
        Model.Check(directory);
        Config.Check(directory);
        Resonance.Check(directory);
    }
}
