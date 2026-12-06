import pytest

from app.downloader import loudnorm


def test_target_off_or_thumbnail_is_none():
    assert loudnorm.loudness_target_from({}) is None
    assert (
        loudnorm.loudness_target_from({"normalize_loudness": True, "type": "thumbnail"})
        is None
    )


def test_target_default_and_clamp():
    on = {"normalize_loudness": True, "type": "audio"}
    assert loudnorm.loudness_target_from(on) == -18.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": "abc"}) == -18.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": None}) == -18.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": float("nan")}) == -18.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": -50}) == -30.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": 0}) == -5.0
    assert loudnorm.loudness_target_from({**on, "loudness_target": -16}) == -16.0


@pytest.mark.parametrize(
    "ext,enc",
    [
        ("mp3", "libmp3lame"),
        ("M4A", "aac"),
        ("opus", "libopus"),
        ("webm", "libopus"),
        ("flac", "flac"),
        ("wav", "pcm_s16le"),
        ("mkv", "aac"),
        ("xyz", "aac"),
    ],
)
def test_audio_encoder_args(ext, enc):
    args = loudnorm.audio_encoder_args(ext)
    assert args[:2] == ["-c:a", enc]
    assert ("-b:a" in args) == (enc in ("libmp3lame", "aac", "libopus"))
    if "-b:a" in args:
        assert args[args.index("-b:a") + 1] == "192k"


def test_sample_rate_forced_48k_for_opus():
    assert loudnorm.output_sample_rate(["-c:a", "libopus"], 44100) == 48000
    assert loudnorm.output_sample_rate(["-c:a", "aac"], 44100) == 44100
    assert loudnorm.output_sample_rate(["-c:a", "aac"], None) == 48000


def test_measure_command():
    cmd = loudnorm.build_measure_command("/in.opus", -18.0)
    assert cmd[0] == "ffmpeg"
    assert "/in.opus" in cmd
    assert cmd[-3:] == ["-f", "null", "-"]
    assert "loudnorm=I=-18.0:TP=-1.5:LRA=11:print_format=json" in cmd


def test_parse_measurement_takes_last_json_block():
    stderr = (
        "noise {not json}\n[Parsed_loudnorm_0 @ 0x1]\n{\n"
        ' "input_i" : "-9.52",\n "input_tp" : "0.31",\n "input_lra" : "5.10",\n'
        ' "input_thresh" : "-19.80",\n "target_offset" : "0.12"\n}\n'
    )
    assert loudnorm.parse_measurement(stderr)["input_i"] == "-9.52"


def test_parse_measurement_rejects_silence_and_garbage():
    assert loudnorm.parse_measurement('{"input_i": "-inf", "input_tp": "-inf"}') is None
    assert loudnorm.parse_measurement("no json here") is None


def test_parse_measurement_requires_every_field_the_filter_needs():
    assert loudnorm.parse_measurement('{"input_i": "-9.5"}') is None


def test_normalize_filter():
    m = {
        "input_i": "-9.52",
        "input_tp": "0.31",
        "input_lra": "5.10",
        "input_thresh": "-19.80",
        "target_offset": "0.12",
    }
    assert loudnorm.normalize_filter(-18.0, m) == (
        "loudnorm=I=-18.0:TP=-1.5:LRA=11:measured_I=-9.52:measured_TP=0.31:"
        "measured_LRA=5.10:measured_thresh=-19.80:offset=0.12:linear=true:"
        "print_format=summary"
    )
