"""Swear word detection driven by words.txt."""
import re
from pathlib import Path

TOKEN_RE = re.compile(r"[\w'\u2019*]+(?:-[\w'\u2019*]+)*")
_CENSORED_RE = re.compile(r"[a-z0-9]*\*+[a-z0-9*]*")


def normalize(token: str) -> str:
    """Lowercase and keep only letters, digits and asterisks (drops apostrophes/punctuation)."""
    return re.sub(r"[^a-z0-9*]", "", token.lower())


class _Patterns:
    def __init__(self):
        self.exact, self.prefix, self.suffix, self.contains = set(), [], [], []

    def add(self, pattern: str):
        starts, ends = pattern.startswith("*"), pattern.endswith("*")
        core = normalize(pattern.strip("*"))
        if not core:
            return
        if starts and ends:
            self.contains.append(core)
        elif ends:
            self.prefix.append(core)
        elif starts:
            self.suffix.append(core)
        else:
            self.exact.add(core)

    def match(self, word: str):
        """Return the pattern core that matched (e.g. 'fuck' for 'motherfucking'), or None."""
        if word in self.exact:
            return word
        return (next((p for p in self.prefix if word.startswith(p)), None)
                or next((x for x in self.suffix if word.endswith(x)), None)
                or next((c for c in self.contains if c in word), None))


class SwearList:
    def __init__(self, text: str):
        self.strong, self.mild, self.allow = _Patterns(), _Patterns(), _Patterns()
        section = self.strong
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line.lower() in ("[strong]", "[mild]"):
                section = self.mild if line.lower() == "[mild]" else self.strong
            elif line.startswith("!"):
                self.allow.add(line[1:])
            else:
                section.add(line)

    @classmethod
    def load(cls, path: Path) -> "SwearList":
        return cls(Path(path).read_text(encoding="utf-8"))

    def _form_root(self, form: str, include_mild: bool):
        if not form or self.allow.match(form):
            return None
        if "*" in form:
            return form[0] + "*" if len(form) >= 2 and _CENSORED_RE.fullmatch(form) else None
        return self.strong.match(form) or (self.mild.match(form) if include_mild else None)

    def root(self, token: str, include_mild: bool = True):
        """The swear root in a lyric token ("Motherfuckin'," -> "fuck"), "f*" for censored text, else None."""
        parts = [normalize(p) for p in re.split(r"[-\u2013\u2014/]", token)]
        for form in (normalize(token), *parts):
            r = self._form_root(form, include_mild)
            if r:
                return r
        return None

    def is_swear(self, token: str, include_mild: bool = True) -> bool:
        return self.root(token, include_mild) is not None

    def roots(self, text: str, include_mild: bool = True) -> set:
        return {self.root(m.group(), include_mild) for m in TOKEN_RE.finditer(text)} - {None}

    def find(self, text: str, include_mild: bool = True):
        """Yield (start, end) character spans of swears in text."""
        for m in TOKEN_RE.finditer(text):
            if self.is_swear(m.group(), include_mild):
                yield m.start(), m.end()

    def censor(self, text: str, include_mild: bool = True) -> str:
        out, last = [], 0
        for start, end in self.find(text, include_mild):
            word = text[start:end]
            out.append(text[last:start] + word[0] + "*" * (len(word) - 1))
            last = end
        return "".join(out) + text[last:]

    def count(self, text: str, include_mild: bool = True) -> int:
        return sum(1 for _ in self.find(text, include_mild))
