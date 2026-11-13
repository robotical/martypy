"""Speech audio processing and playback using pip-installed codecs."""
import threading
import time
from typing import Tuple

import lameenc
import miniaudio


def prepare_speech(data: bytes, playback_rate: float) -> Tuple[bytes, int]:
    """Return MP3 speech at the requested rate and its actual duration in ms."""
    audio = miniaudio.mp3_read_s16(data)
    if playback_rate == 1:
        return data, round(audio.duration * 1000)

    # Reinterpret the input rate before resampling, changing pitch and speed
    # together to preserve the existing Marty/Blocks voice effects.
    # Use at least 24 kHz on output to keep MP3 frame padding short, including
    # when the speech service returns its usual 8 kHz recordings.
    output_rate = max(24000, audio.sample_rate)
    pcm = miniaudio.convert_frames(
        audio.sample_format, audio.nchannels,
        int(audio.sample_rate * playback_rate), audio.samples.tobytes(),
        audio.sample_format, audio.nchannels, output_rate,
    )
    encoder = lameenc.Encoder()
    encoder.set_in_sample_rate(output_rate)
    encoder.set_out_sample_rate(output_rate)
    encoder.set_channels(audio.nchannels)
    encoder.set_bit_rate(64 if output_rate <= 24000 else 128)
    encoder.set_quality(2)
    encoder.silence()
    encoded = bytes(encoder.encode(bytes(pcm)) + encoder.flush())
    # MP3 encoding adds frame padding, so measure the bytes Marty will play.
    duration_ms = round(miniaudio.mp3_get_info(encoded).duration * 1000)
    return encoded, duration_ms


def play_mp3(data: bytes) -> None:
    """Play MP3 bytes through the computer and wait for playback to finish."""
    audio = miniaudio.mp3_read_s16(data)
    finished = threading.Event()
    source = miniaudio.stream_raw_pcm_memory(
        audio.samples, audio.nchannels, audio.sample_width,
    )
    stream = miniaudio.stream_with_callbacks(source, end_callback=finished.set)
    next(stream)
    buffer_ms = 100
    try:
        with miniaudio.PlaybackDevice(
            output_format=audio.sample_format, nchannels=audio.nchannels,
            sample_rate=audio.sample_rate, buffersize_msec=buffer_ms,
        ) as device:
            device.start(stream)
            if not finished.wait(timeout=audio.duration + 5):
                raise RuntimeError("Computer speech playback did not finish")
            # The final samples have reached the device; let its buffer drain.
            time.sleep(buffer_ms / 1000)
    finally:
        stream.close()
        source.close()
