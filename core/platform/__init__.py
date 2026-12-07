from .base import BaseMusicPlayer
from .kugou import KuGouMusic
from .kuwo import KuwoMusic
from .netease import NetEaseMusic
from .qqmusic import QQMusic

__all__ = [
    "BaseMusicPlayer",
    "NetEaseMusic",
    "KuwoMusic",
    "QQMusic",
    "KuGouMusic",
]
