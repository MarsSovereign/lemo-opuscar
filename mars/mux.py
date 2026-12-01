"""Cross-platform port of core/render/mux.sh (Windows has no sh/dd/od/awk). Same arguments, checks and output:

    python mars/mux.py video.mp4 mix.wav out.mp4 [fps=24] [grain=2]

Two-pass loudnorm to -14 LUFS / true peak -1.2 dB, then a 4x oversampled limiter at -1.6 dBFS; if the AAC-encoded film still
peaks above -1 dBTP the audio is encoded again lower (picture copied, up to 3 times). A mix above 0 LUFS is turned down first.
Film grain (0 = none), silence padding when the audio is short, refuses missing / damaged / truncated audio and ffmpeg < 7,
writes to a temporary file and renames it (never a partial film, never touches an earlier one on failure), prints the measured loudness.
LEMO_COLOR=bt709 writes limited-range BT.709 (default: full range, as video.mjs outputs). Exit 0 = film written, 1 = any failure.
Keep it in step with core/render/mux.sh when upstream changes that script.
"""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import tool, utf8_console  # noqa: E402

BENIGN = re.compile(r'Ignoring maximum wav data size|Packet corrupt \(stream = \d+, dts = NOPTS\)|corrupt input packet in stream \d+')
ERRWORDS = re.compile(r'error|invalid|corrupt|header missing|overread|truncat|incomplete', re.I)


def die(msg: str) -> None:
    print(f'mux.py: {msg}', file=sys.stderr)
    sys.exit(1)


def num(s: str) -> bool:
    return bool(re.fullmatch(r'[0-9.]+', s or ''))


def wav_truncated(path: str) -> bool:
    """True when a WAV header declares more audio than the file holds (a placeholder length 0 / 0xFFFFFFFF = unknown)."""
    try:
        with open(path, 'rb') as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] != b'RIFF' or head[8:12] != b'WAVE':
                return False
            size = os.path.getsize(path)
            off = 12
            while off + 8 <= size:
                f.seek(off)
                cid, ln = struct.unpack('<4sI', f.read(8))
                if cid == b'data':
                    if ln in (0, 0xFFFFFFFF):
                        return False
                    return off + 8 + ln > size
                off += 8 + ln + (ln & 1)
    except OSError:
        return False
    return False


def duration(ffprobe: str, path: str) -> float:
    r = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    try:
        return float(r.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0.0


def main() -> None:
    utf8_console()
    a = sys.argv[1:]
    if len(a) < 3:
        die('usage: python mars/mux.py video.mp4 mix.wav out.mp4 [fps=24] [grain=2]')
    V, A, O = a[0], a[1], a[2]
    FPS = a[3] if len(a) > 3 else '24'
    GR = a[4] if len(a) > 4 else '2'
    if not os.path.isfile(V):
        die(f'video not found: {V}')
    if not os.path.isfile(A):
        die(f'audio not found: {A}')
    if not num(FPS):
        die(f"fps must be a number, got '{FPS}'")
    if not num(GR):
        die(f"grain must be a number (0 = none), got '{GR}'")
    color = os.environ.get('LEMO_COLOR', '')
    if color not in ('', 'bt709'):
        die(f"LEMO_COLOR must be bt709 or unset, got '{color}'")
    ffmpeg, ffprobe = tool('ffmpeg'), tool('ffprobe')
    # ffmpeg 7 or newer (older ones misreport the audio's length or reject the limiter's options); a git build's non-number passes
    first = subprocess.run([ffmpeg, '-version'], capture_output=True, text=True, encoding='utf-8', errors='replace').stdout.split('\n')[0]
    m = re.match(r'ffmpeg version n?(\d+)\.', first)
    if m and int(m.group(1)) < 7:
        die(f'needs ffmpeg 7 or newer, found {first.split()[2]}: update ffmpeg (Windows: a gyan.dev or BtbN "full" build)')

    # first pass: measure loudness
    r = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', A],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    if not r.stdout.strip():
        die(f"no audio stream in '{A}' (is it really the mixed audio file?)")
    r = subprocess.run([ffmpeg, '-hide_banner', '-nostats', '-progress', 'pipe:2', '-i', A,
                        '-af', 'loudnorm=I=-14:TP=-1.2:LRA=11:print_format=json', '-f', 'null', '-'],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    M = r.stderr
    if r.returncode:
        die(f"ffmpeg cannot read the audio '{A}': " + ' '.join(M.strip().splitlines()[-2:]))
    if wav_truncated(A):
        die(f"the WAV file '{A}' is cut off: its header promises more audio than the file contains (was the write interrupted?)")
    errs = [ln for ln in M.splitlines() if ln.startswith('[') and ERRWORDS.search(ln)]
    bad = [ln for ln in errs if not BENIGN.search(ln)][:2]
    if bad:
        die(f"the audio '{A}' is damaged; ffmpeg reported while decoding it:\n" + '\n'.join(bad))
    dec = 0.0
    times = [ln.split('=', 1)[1] for ln in M.splitlines() if ln.startswith('out_time=')]
    if times and not times[-1].startswith('-') and ':' in times[-1]:
        h, m, s = times[-1].split(':')
        dec = int(h) * 3600 + int(m) * 60 + float(s)
    cont = duration(ffprobe, A)
    if 'Estimating duration from bitrate' not in M and cont > 0 and cont - dec > max(cont * 0.05, 0.15):
        die(f"only {dec:g} s of the {cont:g} s that '{A}' claims could be decoded: the file is damaged or cut off")
    if errs:
        print(f"mux.py: note: ffmpeg complained about the header/ending of '{A}' (typical of a WAV streamed with "
              f"'ffmpeg … -f wav -', whose length is a placeholder), but all {dec:g} s decoded; continuing", file=sys.stderr)
    j = re.search(r'\{[^{}]*"input_i"[^{}]*\}', M, re.S)
    meas = json.loads(j.group(0)) if j else {}
    keys = ('input_i', 'input_tp', 'input_lra', 'input_thresh', 'target_offset')
    ok = lambda m: all(m.get(k) and not re.search(r'inf|nan', str(m[k])) for k in keys)  # noqa: E731
    norm = ok(meas)
    # loudnorm takes a measured loudness of 0 LUFS at most: a louder (badly clipped) mix is turned down to about -14 LUFS first
    PRE = ''
    if norm and float(meas['input_i']) > 0:
        pg = f"{float(meas['input_i']) + 14:.2f}"
        PRE = f'volume=-{pg}dB,'
        print(f"mux.py: warning: the mix measures {meas['input_i']} LUFS, louder than the 0 LUFS loudnorm accepts (it is almost certainly "
              f'clipping); turning it down {pg} dB before normalising. Lower the mix and mux again', file=sys.stderr)
        r = subprocess.run([ffmpeg, '-hide_banner', '-nostats', '-i', A, '-af', f'{PRE}loudnorm=I=-14:TP=-1.2:LRA=11:print_format=json',
                            '-f', 'null', '-'], capture_output=True, text=True, encoding='utf-8', errors='replace')
        if r.returncode:
            die(f"ffmpeg cannot measure the turned-down audio '{A}': " + ' '.join(r.stderr.strip().splitlines()[-2:]))
        j = re.search(r'\{[^{}]*"input_i"[^{}]*\}', r.stderr, re.S)
        meas = json.loads(j.group(0)) if j else {}
        if not ok(meas):
            die(f"could not measure '{A}' even turned down {pg} dB")
    if norm:
        LN = (f"{PRE}loudnorm=I=-14:TP=-1.2:LRA=11:measured_I={meas['input_i']}:measured_TP={meas['input_tp']}:"
              f"measured_LRA={meas['input_lra']}:measured_thresh={meas['input_thresh']}:offset={meas['target_offset']}:linear=true")
    else:
        LN = 'anull'
        print('mux.py: warning: the audio is silent or quieter than -70 LUFS, so loudness normalisation was skipped', file=sys.stderr)

    # true-peak guard: a 4x oversampled limiter (192 kHz sees the peaks between samples); latency=1 takes back its 10 ms look-ahead
    def lim(c: float) -> str:
        return f',aresample=192000,alimiter=limit={10 ** (c / 20):.4f}:attack=10:release=200:level=disabled:latency=1' if norm else ''
    ceil = -1.6

    # pad with silence if the audio is shorter than the picture
    VD, AD = duration(ffprobe, V), duration(ffprobe, A)
    PAD = ''
    if AD > 0 and VD > 0 and AD < VD - 0.02:
        PAD = f',apad=whole_dur={VD}'
        print(f'mux.py: note: the audio ({AD} s) is shorter than the video ({VD} s); padding it with silence', file=sys.stderr)

    VF = f'fps={FPS}' if GR == '0' else f'fps={FPS},noise=c0s={GR}:allf=t'
    if color == 'bt709':
        VF += (',scale=in_range=pc:out_range=tv:out_color_matrix=bt709,format=yuv420p,'
               'setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709')
        CARGS = ['-color_range', 'tv', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709']
    else:
        VF += ',format=yuv420p'
        CARGS = []

    def measure() -> list[str]:
        r = subprocess.run([ffmpeg, '-hide_banner', '-nostats', '-i', O, '-vn', '-af', 'ebur128=peak=true', '-f', 'null', '-'],
                           capture_output=True, text=True, encoding='utf-8', errors='replace')
        return [ln for ln in r.stderr.splitlines() if re.match(r'^\s+(I|LRA|Peak):', ln)][:3]

    # written beside the output (keeping its extension, which picks the container) and renamed when complete,
    # so Ctrl-C or a failed re-mux never touches an earlier good film
    TMP = f'{O}.{os.getpid()}.part{Path(O).suffix or ".mp4"}'
    try:
        cmd = [ffmpeg, '-y', '-loglevel', 'error', '-i', V, '-i', A,
               '-filter_complex', f'[0:v]{VF}[v];[1:a]{LN}{lim(ceil)},aresample=48000{PAD}[a]',
               '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-preset', 'slow', '-crf', '19', '-r', FPS, *CARGS,
               '-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart', '-shortest', TMP]
        if subprocess.call(cmd):
            die(f"ffmpeg failed while writing '{O}' (its message is above)")
        if not os.path.isfile(TMP) or os.path.getsize(TMP) == 0:
            die(f"no output was written to '{O}'")
        os.replace(TMP, O)
        print(O)
        R, n = measure(), 0
        # AAC encoding adds inter-sample peaks: while the film peaks above -1 dBTP, encode the audio again lower (picture copied, up to 3x)
        while norm and n < 3:
            op = value(R, 'Peak:')
            if op is None or op <= -1:
                break
            ceil = round(ceil - (op + 1.3), 2)
            n += 1
            print(f'mux.py: note: true peak {op} dB after encoding; encoding the audio again with the limiter at {ceil} dBFS (picture copied)',
                  file=sys.stderr)
            if subprocess.call([ffmpeg, '-y', '-loglevel', 'error', '-i', O, '-i', A,
                                '-filter_complex', f'[1:a]{LN}{lim(ceil)},aresample=48000{PAD}[a]',
                                '-map', '0:v', '-map', '[a]', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '256k', '-movflags', '+faststart',
                                '-shortest', TMP]):
                die(f"ffmpeg failed while encoding the audio of '{O}' again (its message is above)")
            if not os.path.isfile(TMP) or os.path.getsize(TMP) == 0:
                die(f"could not replace '{O}' with the re-encoded film")
            os.replace(TMP, O)
            R = measure()
    finally:
        Path(TMP).unlink(missing_ok=True)
    print('\n'.join(R))
    if norm:
        oi, op = value(R, 'I:'), value(R, 'Peak:')
        if oi is not None and op is not None and (oi < -15 or oi > -13 or op > -1):
            print(f'mux.py: warning: the film missed the target (-14 LUFS, true peak <= -1 dB): measured {oi} LUFS, peak {op} dB. '
                  'The mix is probably clipping or has very hot peaks: lower it and tame the peaks, then mux again', file=sys.stderr)


def value(R: list[str], key: str) -> float | None:
    """A number from ebur128's summary lines ('I:', 'Peak:'), or None."""
    for ln in R:
        p = ln.split()
        if p and p[0] == key:
            try:
                return float(p[1])
            except (IndexError, ValueError):
                return None
    return None


if __name__ == '__main__':
    main()
