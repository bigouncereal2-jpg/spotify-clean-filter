"""Run a song file through the real filter engine (offline, as fast as the GPU allows) and save the cleaned result."""
import sys, time, wave, json, threading, numpy as np, av; sys.path.insert(0, ".")
import engine
src, out = sys.argv[1], sys.argv[2]
strict = "--loose" not in sys.argv

def load(path):
    c = av.open(path); r = av.AudioResampler(format="flt", layout="stereo", rate=44100)
    chunks = [f.to_ndarray().reshape(-1, 2) for fr in c.decode(audio=0) for f in r.resample(fr)]
    c.close(); return np.concatenate(chunks).astype(np.float32)

audio = load(src)
eng = engine.FilterEngine(".", engine.Settings(strict=strict))
eng.offline = True
eng._load_models()
for fn in (eng._separate_loop, eng._asr_loop):
    threading.Thread(target=eng._guard(fn), daemon=True).start()
tail = np.zeros((12 * 44100, 2), np.float32)
data = np.concatenate([audio, tail]); pos = 0; rendered = 0; outs = []; decs = []; t0 = time.time()
while rendered < len(audio):
    if pos < len(data) and eng.mix.head - max(eng.final_sample, 0) < 14 * 44100:
        eng._append(data[pos:pos + 22050]); pos += 22050
    else:
        time.sleep(0.02)
    while eng.final_sample - rendered >= 4410 and rendered < len(audio):
        outs.append(eng.render(rendered, 4410))
        decs.append(eng.dec[(np.arange(rendered // 441, (rendered + 4410) // 441)) % len(eng.dec)].copy())
        rendered += 4410
    if eng.shared.status == "error": raise SystemExit(eng.shared.detail)
res = np.concatenate(outs)[:len(audio)]
print(f"processed {len(audio)/44100:.0f}s in {time.time()-t0:.0f}s")
dec = np.concatenate(decs)[: len(audio) // 441]
with wave.open(out, "wb") as f:
    f.setnchannels(2); f.setsampwidth(2); f.setframerate(44100); f.writeframes((np.clip(res, -1, 1) * 32767).astype("<i2").tobytes())
np.save(out + ".dec.npy", dec)
words = [(round(w["sample"] / 44100, 2), w["text"], w["swear"], w["unsure"]) for w in eng.shared.words]
json.dump(words, open(out + ".words.json", "w"))
print("plays %.0f%%  vocals removed %.0f%%  silenced %.0f%%" % tuple(100 * (dec == k).mean() for k in (0, 1, 2)))
print("heard:", " ".join(("[" + t + "]") if sw else (t + ("?" if u else "")) for _, t, sw, u in words))
