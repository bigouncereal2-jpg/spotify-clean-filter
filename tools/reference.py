"""Several independent transcriptions of a file's vocals; prints every swear any pass hears, with times."""
import sys, wave, json, numpy as np, av; sys.path.insert(0, ".")
import asr, swears, vocals
path, tag = sys.argv[1], sys.argv[2]
PROMPT = "Uncensored explicit rap lyrics: fuck, shit, bitch, nigga, pussy, dick, hoe, molested, ass."
def load(p):
    c = av.open(p); r = av.AudioResampler(format="flt", layout="stereo", rate=44100)
    a = np.concatenate([f.to_ndarray().reshape(-1, 2) for fr in c.decode(audio=0) for f in r.resample(fr)]); c.close(); return a.astype(np.float32)
a = load(path)
v = vocals.VocalIsolator("models/Kim_Vocal_2.onnx").separate(a)
v16 = asr.to_16k_mono(v, 44100); m16 = asr.to_16k_mono(a, 44100)
sw = swears.SwearList.load("words.txt")
passes = []
for model in ("large-v3", "large-v3-turbo"):
    rec = asr.Recognizer(model, models_dir="models")
    for name, audio, prompt, off in (("vox", v16, None, 0.0), ("vox+prompt", v16, PROMPT, 1.5), ("mix+prompt", m16, PROMPT, 0.75)):
        words = []
        for s0 in np.arange(off, len(audio) / 16000 - 3, 3.0):
            for w in rec.words(audio[int(s0 * 16000):int((s0 + 9) * 16000)], prompt):
                words.append((round(s0 + w.start, 2), round(s0 + w.end, 2), w.text, round(w.prob, 2)))
        passes.append((f"{model}/{name}", words))
        hits = sorted({(round(t, 1), x) for t, e, x, p in words if sw.is_swear(x)})
        print(f"{tag} {model}/{name}: {len(hits)} swear hits:", hits, flush=True)
json.dump(passes, open(f"tools/ref_{tag}.json", "w"))
