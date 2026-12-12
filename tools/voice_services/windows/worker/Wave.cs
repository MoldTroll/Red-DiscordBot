using System.Buffers.Binary;

namespace RedVoice.Worker;

internal sealed class AudioTooLongException : Exception { }

internal static class Wave
{
    internal static byte[] Encode(ReadOnlySpan<byte> pcm, int rate)
    {
        if (pcm.IsEmpty || pcm.Length % 2 != 0 || pcm.Length > rate * 240)
            throw new InvalidDataException();
        byte[] wav = new byte[44 + pcm.Length];
        "RIFF"u8.CopyTo(wav);
        BinaryPrimitives.WriteInt32LittleEndian(wav.AsSpan(4), wav.Length - 8);
        "WAVEfmt "u8.CopyTo(wav.AsSpan(8));
        BinaryPrimitives.WriteInt32LittleEndian(wav.AsSpan(16), 16);
        BinaryPrimitives.WriteInt16LittleEndian(wav.AsSpan(20), 1);
        BinaryPrimitives.WriteInt16LittleEndian(wav.AsSpan(22), 1);
        BinaryPrimitives.WriteInt32LittleEndian(wav.AsSpan(24), rate);
        BinaryPrimitives.WriteInt32LittleEndian(wav.AsSpan(28), rate * 2);
        BinaryPrimitives.WriteInt16LittleEndian(wav.AsSpan(32), 2);
        BinaryPrimitives.WriteInt16LittleEndian(wav.AsSpan(34), 16);
        "data"u8.CopyTo(wav.AsSpan(36));
        BinaryPrimitives.WriteInt32LittleEndian(wav.AsSpan(40), pcm.Length);
        pcm.CopyTo(wav.AsSpan(44));
        return wav;
    }

    internal static ReadOnlyMemory<byte> Decode(byte[] wav, int rate, int maxSeconds)
    {
        static int Int(ReadOnlySpan<byte> bytes) => BinaryPrimitives.ReadInt32LittleEndian(bytes);
        static int Short(ReadOnlySpan<byte> bytes) => BinaryPrimitives.ReadUInt16LittleEndian(bytes);
        ReadOnlySpan<byte> bytes = wav;
        if (bytes.Length < 44 || !bytes[..4].SequenceEqual("RIFF"u8) || Int(bytes[4..]) != bytes.Length - 8 ||
            !bytes[8..12].SequenceEqual("WAVE"u8)) throw new InvalidDataException();
        bool format = false;
        ReadOnlyMemory<byte>? pcm = null;
        for (int offset = 12; offset < bytes.Length;)
        {
            var chunk = bytes[offset..];
            if (chunk.Length < 8) throw new InvalidDataException();
            int size = Int(chunk[4..]);
            if (size < 0 || size > chunk.Length - 8 - (size & 1)) throw new InvalidDataException();
            if (chunk[..4].SequenceEqual("fmt "u8))
            {
                if (format || size < 16 || Short(chunk[10..]) != 1 || Int(chunk[12..]) != rate ||
                    Int(chunk[16..]) != rate * 2 || Short(chunk[20..]) != 2 || Short(chunk[22..]) != 16)
                    throw new InvalidDataException();
                int codec = Short(chunk[8..]);
                // 확장 WAV는 PCM 하위 형식과 유효 비트 수까지 확인한다.
                if (codec != 1 && !(codec == 0xfffe && size >= 40 && Short(chunk[24..]) >= 22 &&
                    Short(chunk[24..]) <= size - 18 && Short(chunk[26..]) == 16 &&
                    new Guid(chunk[32..48]) == new Guid("00000001-0000-0010-8000-00aa00389b71")))
                    throw new InvalidDataException();
                format = true;
            }
            else if (chunk[..4].SequenceEqual("data"u8))
            {
                if (!format || pcm != null || size % 2 != 0) throw new InvalidDataException();
                if (size > 2L * rate * maxSeconds) throw new AudioTooLongException();
                pcm = wav.AsMemory(offset + 8, size);
            }
            offset += 8 + size + (size & 1);
        }
        return pcm ?? throw new InvalidDataException();
    }
}
