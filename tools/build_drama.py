"""
오디오 드라마판 — 시나리오 웹북을 해설(지문) 목소리 1명 + 인물별 목소리로 미리 녹음한다 (Edge TTS).

한 문단 = 한 화자. 문단 수·순서는 novel-data.js와 같아서 cues.json의 starts가 그대로 맞는다.
출력: audio/d/ch{N}.mp3 + audio/d/cues.json   (남·여 판 audio/m, audio/f 와 같은 모양)

화자 판정(문단 한 줄 기준):
  - "이름 : (지시) 대사"   → 그 인물 목소리로 대사만(지시는 읽지 않음. 지시뿐이면 해설 목소리가 읽음)
  - "화면 — 글자"         → 해설 목소리가 "화면"이라고 말한 뒤 글자를 '화면 목소리'로 읽음
  - "S#n. 장소 — 시간"    → 해설 목소리(S#n 제외)
  - "— 기록 한 줄"        → 해설 목소리(앞의 줄표 제외)
  - 그 밖(지문·날짜)       → 해설 목소리
목소리 배정은 tools/drama_voices.json (narrator / screen / speakers / aliases / fallback).

사용:  python tools/build_drama.py            (이어 만들기: 끝난 장은 건너뜀)
       python tools/build_drama.py --force    (전부 다시)
       python tools/build_drama.py --table    (녹음 없이 화자별 문단 수·목소리 표만 출력)
       python tools/build_drama.py --sample out.mp3 --chapter 2 --limit 20   (일부만 시험 녹음)
필요: pip install edge-tts mutagen  /  ffmpeg
"""
import asyncio
import io
import json
import pathlib
import re
import subprocess
import sys
import time
from collections import Counter

import edge_tts
from mutagen.mp3 import MP3

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "audio" / "d"
CFG = json.loads((pathlib.Path(__file__).resolve().parent / "drama_voices.json").read_text(encoding="utf-8"))
CONCURRENCY = 4
FORCE = "--force" in sys.argv


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def load_novel():
    src = (ROOT / "novel-data.js").read_text(encoding="utf-8")
    return json.loads(src[src.index("{"): src.rindex("}") + 1])


DIALOGUE = re.compile(r"^([^:<(]{1,24}?)(?: \(([^)]+)\))? : (.*)$", re.S)
SCREEN = re.compile(r"^((?:태블릿 |노트북 )?화면|알림|자막) — (.+)$", re.S)
SCENE = re.compile(r"^S#\d+\.\s*")


def profile(label, tag=None):
    """배정: "이름|꼬리표"(예: 모경|전화 속 목소리) → 이름(별칭 적용) → fallback"""
    spk = CFG["speakers"]
    if tag and f"{label}|{tag}" in spk:
        return spk[f"{label}|{tag}"], True
    label = CFG.get("aliases", {}).get(label, label)
    if tag and f"{label}|{tag}" in spk:
        return spk[f"{label}|{tag}"], True
    return spk.get(label) or CFG["fallback"], label in spk


def pieces(text):
    """한 문단 → [(음성 설정, 읽을 글)] 과 화자 이름(표용)"""
    t = text.replace("*", "").strip()
    m = DIALOGUE.match(t)
    if m and not SCREEN.match(t):
        who, tag, rest = m.group(1).strip(), m.group(2), m.group(3).strip()
        spoken = re.sub(r"^\((?:[^)]*)\)\s*", "", rest).strip()
        if not spoken:  # (대답이 없다) 처럼 지시뿐인 대사 → 해설이 읽는다
            return [(CFG["narrator"], rest.strip("() "))], "(지시)"
        cfg, _known = profile(who, tag)
        return [(cfg, spoken)], (f"{who}|{tag}" if tag and f"{who}|{tag}" in CFG["speakers"] else who)
    s = SCREEN.match(t)
    if s:
        return [(CFG["narrator"], "화면."), (CFG["screen"], s.group(2).strip())], "화면"
    t = SCENE.sub("", t)
    t = re.sub(r"^— ", "", t)
    return [(CFG["narrator"], t)], "해설"


def silence(seconds=1.0):
    return subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", str(seconds),
                           "-c:a", "libmp3lame", "-b:a", "48k", "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "-"],
                          capture_output=True, check=True).stdout


async def synth(text, cfg, sem, tries=5):
    if not re.search(r"[가-힣A-Za-z0-9]", text):
        return silence()
    last = None
    async with sem:
        for i in range(tries):
            try:
                comm = edge_tts.Communicate(text, cfg["voice"], rate=cfg.get("rate", "+0%"), pitch=cfg.get("pitch", "+0Hz"))
                buf = io.BytesIO()
                async for chunk in comm.stream():
                    if chunk["type"] == "audio":
                        buf.write(chunk["data"])
                data = buf.getvalue()
                if len(data) < 400:
                    raise RuntimeError("empty audio")
                return data
            except Exception as e:
                last = e
                await asyncio.sleep(1.5 * (i + 1))
    raise last


def mp3_seconds(data):
    return MP3(io.BytesIO(data)).info.length


async def paragraph_audio(text, sem):
    parts, _who = pieces(text)
    datas = await asyncio.gather(*(synth(txt, cfg, sem) for cfg, txt in parts))
    return b"".join(datas)


async def build_chapter(ch, sem, limit=None):
    title = f"{ch['number']}. {ch['subtitle']}."
    paras = ch["paragraphs"][:limit] if limit else ch["paragraphs"]
    datas = await asyncio.gather(synth(title, CFG["narrator"], sem), *(paragraph_audio(p, sem) for p in paras))
    out = io.BytesIO()
    t = 0.0
    starts = []
    for i, d in enumerate(datas):
        if i > 0:
            starts.append(round(t, 3))
        out.write(d)
        t += mp3_seconds(d)
    return out.getvalue(), {"starts": starts, "duration": round(t, 3)}


def table(novel):
    c = Counter()
    for ch in novel["chapters"]:
        for p in ch["paragraphs"]:
            c[pieces(p)[1]] += 1
    print(f"{'화자':<14}{'문단':>6}  목소리")
    for who, n in c.most_common():
        if who in ("해설", "화면", "(지시)"):
            cfg = CFG["narrator"] if who != "화면" else CFG["screen"]
            tag = ""
        else:
            w, _, tg = who.partition("|")
            cfg, known = profile(w, tg or None)
            tag = "" if known else "  ← 배정 안 됨(fallback)"
        print(f"{who:<14}{n:>6}  {cfg['voice'].split('-')[-1]} {cfg.get('rate', '')} {cfg.get('pitch', '')}{tag}")
    unknown = [w for w in c if w not in ("해설", "화면", "(지시)") and not profile(*w.partition("|")[::2] if "|" in w else (w,))[1]]
    print("\n배정 안 된 화자:", unknown or "없음")


async def main():
    novel = load_novel()
    if "--table" in sys.argv:
        table(novel)
        return
    sem = asyncio.Semaphore(CONCURRENCY)
    if "--sample" in sys.argv:
        ch = next(c for c in novel["chapters"] if c["id"] == int(arg("--chapter", "1")))
        data, cue = await build_chapter(ch, sem, int(arg("--limit", "20")))
        pathlib.Path(arg("--sample")).write_bytes(data)
        print(f"sample: {len(cue['starts'])} paras, {cue['duration']:.1f}s -> {arg('--sample')}")
        return
    OUT.mkdir(parents=True, exist_ok=True)
    cues_path = OUT / "cues.json"
    cues = {"voice": "drama", "chapters": {}}
    if cues_path.exists() and not FORCE:
        try:
            cues["chapters"] = json.loads(cues_path.read_text(encoding="utf-8")).get("chapters", {})
        except Exception:
            pass
    t0 = time.time()
    for ch in novel["chapters"]:
        k = str(ch["id"])
        mp3_path = OUT / f"ch{ch['id']}.mp3"
        if k in cues["chapters"] and mp3_path.exists() and not FORCE:
            print(f"d/ch{k}: cached", flush=True)
            continue
        data, cue = await build_chapter(ch, sem)
        mp3_path.write_bytes(data)
        cues["chapters"][k] = cue
        cues_path.write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
        print(f"d/ch{k}: {len(ch['paragraphs'])} paras, {cue['duration']/60:.1f} min, {len(data)/1e6:.1f} MB, "
              f"elapsed {time.time()-t0:.0f}s", flush=True)
    total = sum(c["duration"] for c in cues["chapters"].values())
    size = sum(p.stat().st_size for p in OUT.glob("*.mp3")) / 1e6
    print(f"d done: {total/60:.1f} min of audio, {size:.1f} MB", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
