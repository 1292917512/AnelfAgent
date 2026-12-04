"""将流式 WAV 的长度占位值收束为已完整接收的文件长度。"""

import struct

_STREAM_LENGTHS = frozenset({0x7FFFFF9B, 0x7FFFFFFE, 0x7FFFFFFF, 0xFFFFFFFF})


def finalize_wav(audio: bytes) -> bytes:
    """保留 PCM 和附加块；仅改写非可寻址流使用的 RIFF/data 长度占位值。"""
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return audio
    offset = 12
    while offset + 8 <= len(audio):
        kind, size = struct.unpack_from("<4sI", audio, offset)
        remaining = len(audio) - offset - 8
        if kind == b"data" and size > remaining and size in _STREAM_LENGTHS:
            result = bytearray(audio)
            struct.pack_into("<I", result, 4, len(audio) - 8)
            struct.pack_into("<I", result, offset + 4, remaining)
            return bytes(result)
        offset += 8 + size + (size % 2)
    return audio
