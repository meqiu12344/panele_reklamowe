"""
Matematyka przejść karuzeli (bez OpenGL — łatwa do testowania).

Dla postępu t ∈ [0, 1] zwraca parametry dwóch warstw: wychodzącej i wchodzącej.
Wchodząca jest rysowana na wierzchu. Krzywa czasu taka sama jak w odtwarzaczu webowym
(cubic-bezier(0.25, 0.46, 0.45, 0.94)), więc ekran zachowuje się jak dotychczas, tylko płynniej.
"""
import math
from dataclasses import dataclass


@dataclass
class Layer:
    alpha: float = 1.0
    scale: float = 1.0
    offset_x: float = 0.0   # przesunięcie w szerokościach ekranu (-1 = cały ekran w lewo)
    rotate_y: float = 0.0   # obrót wokół osi pionowej (radiany)
    visible: bool = True


def cubic_bezier(p1x, p1y, p2x, p2y):
    """Funkcja czasu jak w CSS: zwraca f(x) dla krzywej (0,0)-(p1)-(p2)-(1,1)."""
    def coord(t, a, b):
        return 3 * a * (1 - t) ** 2 * t + 3 * b * (1 - t) * t ** 2 + t ** 3

    def deriv(t, a, b):
        return 3 * a * (1 - t) ** 2 + 6 * (b - a) * (1 - t) * t + 3 * (1 - b) * t ** 2

    def solve(x):
        if x <= 0:
            return 0.0
        if x >= 1:
            return 1.0
        t = x
        for _ in range(8):  # Newton
            d = deriv(t, p1x, p2x)
            if abs(d) < 1e-6:
                break
            t -= (coord(t, p1x, p2x) - x) / d
            t = min(1.0, max(0.0, t))
        return coord(t, p1y, p2y)

    return solve


ease = cubic_bezier(0.25, 0.46, 0.45, 0.94)


def layers(kind, t):
    """(wychodząca, wchodząca) dla przejścia `kind` w chwili t ∈ [0, 1]."""
    t = min(1.0, max(0.0, t))
    e = ease(t)

    if kind == 'none' or t >= 1.0:
        return Layer(visible=False), Layer()

    if kind == 'slide':
        # Nowy slajd wjeżdża z prawej, stary wyjeżdża w lewo
        return Layer(offset_x=-e), Layer(offset_x=1.0 - e)

    if kind == 'zoom':
        # Nowy slajd rośnie z 80% i się pojawia, stary delikatnie „odjeżdża” w głąb
        return Layer(scale=1.0 + 0.06 * e), Layer(scale=0.8 + 0.2 * e, alpha=e)

    if kind == 'flip':
        # Karta obraca się wokół osi pionowej: najpierw znika stary slajd, potem pojawia się nowy
        # Karta lekko się oddala w trakcie obrotu, żeby bliższa krawędź nie wychodziła poza ekran
        if t < 0.5:
            angle = ease(t * 2) * math.pi / 2
            return Layer(rotate_y=angle, scale=1.0 - 0.3 * math.sin(angle)), Layer(visible=False)
        angle = (1.0 - ease((t - 0.5) * 2)) * math.pi / 2
        return Layer(visible=False), Layer(rotate_y=-angle, scale=1.0 - 0.3 * math.sin(angle))

    # fade (domyślnie): stary zostaje pod spodem w pełni widoczny — brak „przygaszenia” w połowie
    return Layer(), Layer(alpha=e)


def duration_for(kind, configured):
    return 0.0 if kind == 'none' else max(0.05, configured)
