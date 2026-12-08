import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lyrics  # noqa: E402
import swears  # noqa: E402


class SwearListTest(unittest.TestCase):
    sw = swears.SwearList.load(ROOT / "words.txt")

    def test_catches_variants(self):
        for word in ["fuck", "Motherfuckin',", "bullshit.", "bitches", "niggas", "pussy", "molested", "f*ck", "s**t",
                     "ass-kicking", "Pornhub"]:
            self.assertTrue(self.sw.is_swear(word), word)

    def test_leaves_clean_words_alone(self):
        for word in ["class", "glass", "hello", "shiitake", "cocktail", "Scunthorpe", "title", "raccoon", "Essex",
                     "therapist", "grape", "Arsenal"]:
            self.assertFalse(self.sw.is_swear(word), word)

    def test_mild_words_are_optional(self):
        self.assertTrue(self.sw.is_swear("damn", include_mild=True))
        self.assertFalse(self.sw.is_swear("damn", include_mild=False))

    def test_censor(self):
        self.assertEqual(self.sw.censor("this shit is good"), "this s*** is good")


class LyricsTest(unittest.TestCase):
    def test_parse_lrc_with_repeats_and_offset(self):
        lines = lyrics.parse_lrc("[offset:+500]\n[00:10.00][00:20.00]Hello there\n[00:12.50]Next line", 30)
        self.assertEqual([round(ln.start, 2) for ln in lines], [9.5, 12.0, 19.5])
        self.assertAlmostEqual(lines[0].end, 12.0)

    def test_lyricsfile_merges_syllables_and_rejects_junk(self):
        good = "lines:\n- text: motherfucker yeah\n  start_ms: 1000\n  end_ms: 3000\n  words:\n" \
               "  - {text: 'mother', start_ms: 1000}\n  - {text: 'fucker ', start_ms: 1400}\n" \
               "  - {text: 'yeah', start_ms: 2000}\n" + "".join(
                   f"- text: a b c\n  start_ms: {4000 + i * 2000}\n  end_ms: {5500 + i * 2000}\n  words:\n"
                   f"  - {{text: 'a ', start_ms: {4000 + i * 2000}}}\n  - {{text: 'b ', start_ms: {4500 + i * 2000}}}\n"
                   f"  - {{text: 'c', start_ms: {5000 + i * 2000}}}\n" for i in range(3))
        parsed = lyrics.parse_lyricsfile(good)
        self.assertEqual([w.text for w in parsed[0].words], ["motherfucker", "yeah"])
        self.assertTrue(lyrics.word_timing_ok(parsed))
        junk = "lines:\n" + "".join(
            f"- text: a b c\n  start_ms: {i * 1000}\n  end_ms: {i * 1000 + 30}\n  words:\n"
            f"  - {{text: 'a ', start_ms: {i * 1000}}}\n  - {{text: 'b ', start_ms: {i * 1000 + 10}}}\n"
            f"  - {{text: 'c', start_ms: {i * 1000 + 20}}}\n" for i in range(4))
        self.assertFalse(lyrics.word_timing_ok(lyrics.parse_lyricsfile(junk)))

    def test_core_title(self):
        self.assertEqual(lyrics.core_title("\u2728 Tap In [V4] (with Ty Dolla $ign) (feat. Tyga)", "Kanye West"), "Tap In")
        self.assertEqual(lyrics.core_title("Song - Remastered 2011"), "Song")

    def test_merge_windows(self):
        self.assertEqual(lyrics.merge_windows([(5, 6), (1, 2), (2.1, 3)]), [(1, 3), (5, 6)])


class RenderTest(unittest.TestCase):
    """Playback must never let unchecked audio through."""

    def test_unchecked_and_silenced_audio_is_silent(self):
        import engine
        eng = engine.FilterEngine.__new__(engine.FilterEngine)
        eng.mix, eng.vox, eng.safe = engine.Ring(2), engine.Ring(2), engine.Ring(2)
        eng.settings = engine.Settings(swear_cut="silence")
        eng.dec = np.zeros(engine.RING_SECONDS * engine.FPS, np.int8)
        eng.routed = True
        tone = np.full((engine.RATE * 4, 2), 0.5, np.float32)
        eng.mix.append(tone)
        eng.vox.write_at(0, tone * 0.5)
        eng.final_floor, eng.final_sample = 0, engine.RATE * 2
        eng.dec[100:150] = engine.SILENCE
        eng.dec[150:160] = engine.NO_VOCALS
        out = eng.render(0, engine.RATE * 4)
        self.assertAlmostEqual(float(out[engine.RATE // 2, 0]), 0.5, places=4)  # clean plays
        self.assertEqual(float(np.abs(out[int(1.05 * engine.RATE):int(1.45 * engine.RATE)]).max()), 0.0)  # cut
        self.assertAlmostEqual(float(out[int(1.55 * engine.RATE), 0]), 0.25, places=4)  # vocals removed
        self.assertEqual(float(np.abs(out[engine.RATE * 2 + 300:]).max()), 0.0)  # not checked yet
        eng.routed = False
        self.assertEqual(float(np.abs(eng.render(0, engine.RATE, live=True)).max()), 0.0)
        eng.routed = True

        # "remove vocals" style: a swear plays the speech-filtered beat, skipped audio stays silent
        eng.settings.swear_cut = "vocals"
        eng.safe.write_at(0, tone * 0.1)
        eng.dec[60:70] = engine.UNCHECKED
        out = eng.render(0, engine.RATE * 2)
        self.assertAlmostEqual(float(out[int(1.2 * engine.RATE), 0]), 0.05, places=4)
        self.assertEqual(float(np.abs(out[int(0.62 * engine.RATE):int(0.68 * engine.RATE)]).max()), 0.0)

    def test_speech_band_cut_keeps_bass_and_drops_voice(self):
        from vocals import speech_band_cut, RATE
        t = np.arange(RATE * 2) / RATE
        bass = np.sin(2 * np.pi * 60 * t)
        voice = np.sin(2 * np.pi * 1000 * t)
        out = speech_band_cut(np.stack([bass + voice] * 2, 1).astype(np.float32))[:, 0]
        mid = slice(RATE // 2, RATE * 3 // 2)
        self.assertGreater(abs(np.dot(out[mid], bass[mid])) / abs(np.dot(bass[mid], bass[mid])), 0.95)
        self.assertLess(abs(np.dot(out[mid], voice[mid])) / abs(np.dot(voice[mid], voice[mid])), 0.05)


if __name__ == "__main__":
    unittest.main()
