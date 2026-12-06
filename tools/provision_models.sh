#!/bin/sh
set -eu

root=/srv/vietdub/models
whisper_size=${WHISPER_SIZE:-small}
case "$whisper_size" in
    tiny|base|small|medium|large-v2|large-v3|turbo|distil-large-v3) ;;
    *) printf 'Unsupported multilingual WHISPER_SIZE: %s\n' "$whisper_size" >&2; exit 1 ;;
esac

whisper_dir="$root/whisper/$whisper_size"
if [ ! -f "$whisper_dir/model.bin" ] || [ ! -f "$whisper_dir/config.json" ] || [ ! -f "$whisper_dir/tokenizer.json" ]; then
    python -c 'import sys; from faster_whisper.utils import download_model; download_model(sys.argv[1], output_dir=sys.argv[2])' "$whisper_size" "$whisper_dir"
fi

if [ -n "${PIPER_VOICE:-}" ]; then
    mkdir -p "$root/piper"
    python -m piper_tts.download_voices --data-dir "$root/piper" "$PIPER_VOICE"
fi

if [ "${PYANNOTE_DOWNLOAD:-0}" = 1 ]; then
    if [ ! -f "$root/pyannote/community-1/config.yaml" ]; then
        if [ -z "${HF_TOKEN:-}" ]; then
            printf 'Log into Hugging Face, accept the Community-1 terms and pass HF_TOKEN to the models service.\n' >&2
            exit 1
        fi
        python -c 'import sys; from huggingface_hub import snapshot_download; snapshot_download("pyannote/speaker-diarization-community-1", local_dir=sys.argv[1])' "$root/pyannote/community-1"
    fi
fi

if [ "$#" -eq 1 ] && [ "$1" = --skip-bandit ]; then
    exit 0
fi

bandit="$root/bandit-v2"
revision=d5563d9031e95fdaa3e5a73d5020b9a0df61adb6
mkdir -p "$bandit"
temporary=$(mktemp -d "$bandit/.provision.XXXXXXXX")
trap 'rm -rf -- "$temporary"' EXIT
if [ ! -e "$bandit/source" ]; then
    git clone --no-checkout https://github.com/kwatcharasupat/bandit-v2.git "$temporary/source"
    git -C "$temporary/source" checkout --detach "$revision"
    mv -T "$temporary/source" "$bandit/source"
fi
if [ "$(git -C "$bandit/source" rev-parse HEAD)" != "$revision" ]; then
    printf 'The installed BandIt source differs from the supported revision: %s\n' "$revision" >&2
    exit 1
fi
if [ ! -f "$bandit/model.ckpt" ]; then
    if [ ! -f /seed/bandit-v2/model.ckpt ]; then
        printf 'BandIt is missing its checkpoint. Review https://zenodo.org/records/12701995 and place the compatible file in models/bandit-v2/model.ckpt.\n' >&2
        exit 2
    fi
    cp /seed/bandit-v2/model.ckpt "$temporary/model.ckpt"
    mv -T "$temporary/model.ckpt" "$bandit/model.ckpt"
fi
