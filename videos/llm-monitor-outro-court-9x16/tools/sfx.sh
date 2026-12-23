#!/usr/bin/env bash
# Rebuild assets/sfx.wav for the 2.5 s outro: sound effects only, same sounds as the 6 s LLM Monitor outro, closer together.
#   0.000 impact-bass-2 + whoosh  symbol draws in (impact tail faded out by 0.8 s)
#   0.200 pop (transient 0.31 s)  pupil pops
#   0.330 whoosh-short            "LLM Monitor" rises
#   0.760 whoosh-short, reversed  "By MarketConnect" is drawn in (peaks at 1.17 s as its letters converge)
#   1.200 click                   the signature locks in place
# Peak-normalised to -1.5 dBFS. Run from the project root.
set -euo pipefail
SFX=../llm-monitor-promo/assets/sfx
OUT=assets/sfx.wav
TMP=$(mktemp -d)
F="aresample=48000,aformat=sample_fmts=flt:channel_layouts=stereo"
ffmpeg -hide_banner -v error -y \
  -i $SFX/impact-bass-2.mp3 -i $SFX/whoosh.mp3 -i $SFX/pop.mp3 -i $SFX/whoosh-short.mp3 -i $SFX/whoosh-short.mp3 -i $SFX/click.mp3 \
  -filter_complex "[0:a]$F,volume=0.19,afade=t=out:st=0.3:d=0.5[a0];[1:a]$F,volume=0.65[a1];[2:a]$F,volume=1.15,adelay=200|200[a2];\
[3:a]$F,volume=0.51,adelay=330|330[a3];[4:a]$F,areverse,volume=0.45,adelay=760|760[a4];[5:a]$F,volume=1.4,adelay=1200|1200[a5];\
[a0][a1][a2][a3][a4][a5]amix=inputs=6:normalize=0:duration=longest,apad=whole_dur=2.5,atrim=0:2.5,afade=t=out:st=2.3:d=0.2[m]" \
  -map "[m]" -c:a pcm_f32le -ar 48000 "$TMP/raw.wav"
PEAK=$(ffmpeg -hide_banner -i "$TMP/raw.wav" -af volumedetect -f null - 2>&1 | awk '/max_volume/ {print $5}')
GAIN=$(python3 -c "print(round(-1.5 - ($PEAK), 2))")
ffmpeg -hide_banner -v error -y -i "$TMP/raw.wav" -af "volume=${GAIN}dB" -c:a pcm_s24le "$OUT"
rm -rf "$TMP"
echo "$OUT written (gain ${GAIN} dB)"
