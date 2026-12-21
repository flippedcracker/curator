"""Make a small fake library (empty video files) for trying Curator: python scripts/sample-library.py .dev"""
import sys
from pathlib import Path

root = Path(sys.argv[1] if len(sys.argv) > 1 else ".dev")
movies = [
    "movies/Heat (1995)/Heat (1995) Bluray-1080p.mkv",
    "movies/Abyss, The (1989)/The Abyss (1989) WEBDL-1080p.mkv",
    "movies/Ant-Man (2015)/Ant-Man.mkv",
    "movies-kids/Up (2009)/Up (2009).mp4",
    "movies-horror/Halloween (1978)/Halloween (1978).mkv",
    "movies-horror/Halloween (2018)/Halloween (2018).mkv",
    "movies/Shared/Alien (1979).mkv",
    "movies/Shared/Aliens (1986).mkv",
]
shows = {
    "shows/Bad Sisters": [(1, 1), (1, 2), (2, 1)],
    "shows-horror/Chucky": [(1, 1), (1, 2), (1, 3)],
    "shows/The Office (US)": [(0, 1), (1, 1), (1, 2)],
}
for m in movies:
    p = root / "movies" / m
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
for show, eps in shows.items():
    name = show.split("/")[-1]
    for s, e in eps:
        season = "Specials" if s == 0 else f"Season {s:02d}"
        p = root / "tv" / show / season / f"{name} - S{s:02d}E{e:02d} - Episode WEBDL-1080p.mkv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
print(f"Sample library in {root}/movies and {root}/tv")
