# Дедупликация по нормализованным названию и адресу.
from .normalize import venue_key


class Deduper:
    """Хранит только SHA-256 хэши ключей, чтобы экономить память."""

    def __init__(self, keys: set[str] | None = None):
        self._seen: set[str] = set(keys or ())

    def add(self, name: str, address: str) -> bool:
        """True — новая запись, False — уже встречалась."""
        key = venue_key(name, address)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def has(self, name: str, address: str) -> bool:
        return venue_key(name, address) in self._seen

    def __len__(self) -> int:
        return len(self._seen)
