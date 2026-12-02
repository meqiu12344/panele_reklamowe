"""Model playlisty odtwarzacza (niezależny od API i od renderowania)."""
import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

TRANSITIONS = ('fade', 'slide', 'zoom', 'flip', 'none')


@dataclass(frozen=True)
class Slide:
    id: int
    kind: str                 # 'image' | 'video'
    url: str
    duration: float           # czas wyświetlania (s)
    media_duration: Optional[float] = None  # długość filmu; gdy znana, film gra do końca
    path: Optional[str] = None  # plik w pamięci podręcznej (ustawiany po pobraniu)

    @property
    def plays_to_end(self):
        return self.kind == 'video' and bool(self.media_duration)

    def with_path(self, path):
        return Slide(self.id, self.kind, self.url, self.duration, self.media_duration, path)


@dataclass
class Playlist:
    slides: list = field(default_factory=list)
    transition: str = 'fade'
    display_time: float = 5.0
    version: str = ''
    next_change_at: Optional[datetime] = None

    @property
    def key(self):
        """Odcisk wszystkiego, co wpływa na odtwarzanie — zmiana oznacza nową playlistę."""
        raw = '|'.join([self.version, self.transition, str(self.display_time)]
                       + [f'{s.id}:{s.kind}:{s.duration}:{s.media_duration}:{s.url}' for s in self.slides])
        return hashlib.sha1(raw.encode()).hexdigest()

    def index_of(self, slide_id):
        for i, s in enumerate(self.slides):
            if s.id == slide_id:
                return i
        return None

    def to_dict(self):
        return {
            'version': self.version,
            'transition': self.transition,
            'display_time': self.display_time,
            'next_change_at': self.next_change_at.isoformat() if self.next_change_at else None,
            'slides': [{'id': s.id, 'kind': s.kind, 'url': s.url, 'duration': s.duration,
                        'media_duration': s.media_duration, 'path': s.path} for s in self.slides],
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            slides=[Slide(**s) for s in data.get('slides', [])],
            transition=data.get('transition', 'fade'),
            display_time=float(data.get('display_time') or 5),
            version=data.get('version', ''),
            next_change_at=_parse_dt(data.get('next_change_at')),
        )

    @classmethod
    def from_api(cls, data):
        """Odpowiedź /api/stand/<id>/ → Playlist (bez ścieżek plików)."""
        display_time = float(data.get('display_time') or 5)
        transition = data.get('transition_animation') or 'fade'
        if transition not in TRANSITIONS:
            transition = 'fade'
        slides = []
        for m in data.get('materials', []):
            kind = m.get('material_type')
            url = m.get('uhd_url') or m.get('file_url')
            if kind not in ('image', 'video') or not url:
                continue
            try:
                duration = float(m.get('duration') or display_time)
            except (TypeError, ValueError):
                duration = display_time
            media = m.get('media_duration')
            try:
                media = float(media) if media else None
            except (TypeError, ValueError):
                media = None
            slides.append(Slide(id=int(m['id']), kind=kind, url=url,
                                duration=max(1.0, duration), media_duration=media))
        return cls(slides=slides, transition=transition, display_time=display_time,
                   version=str(data.get('playlist_version') or ''),
                   next_change_at=_parse_dt(data.get('next_change_at')))


def _parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
