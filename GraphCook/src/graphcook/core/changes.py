from collections.abc import Callable, Hashable, Iterator, Mapping
from typing import Any, Generic, Literal, Protocol, Required, TypeVar, TypedDict

ValueT = TypeVar("ValueT")


class SetChanges[T: Hashable](TypedDict, total=False):
    kind: Required[Literal["set"]]
    added: set[T]
    removed: set[T]


class ValueChange[ValueT](TypedDict):
    kind: Literal["value"]
    old: ValueT
    new: ValueT


class MappingChanges[K: Hashable, V, U](TypedDict, total=False):
    """Complete values for membership changes; patches of type U for updates.

    U may be a ValueChange, SetChanges, MappingChanges, or a union of these.
    A kind-only change is a no-op; the operation groups must be disjoint.
    """

    kind: Required[Literal["map"]]
    added: dict[K, V]
    removed: dict[K, V]
    updated: dict[K, U]


def diff_mapping(before:Mapping, after:Mapping)->MappingChanges:
    added = {k: v for k, v in after.items() if k not in before}
    removed = {k: v for k, v in before.items() if k not in after}
    updated = {k: after[k] for k in after if k in before and before[k] != after[k]}
    return MappingChanges(kind='map', added=added, removed=removed, updated=updated)


type Change = ValueChange[Any] | SetChanges[Any] | MappingChanges[Any, Any, Change]


class ObservableProtocol(Protocol):
    def listen(
        self, callback: Callable[[Change], None]
    ) -> Callable[[], None]:
        ...

    def notify(self, change: Change) -> None:
        ...


def apply_change(target: object, change: Change) -> object:
    """Apply a tagged patch without mutating the target.

    Copy changed containers, sharing untouched values and supplied payloads.
    Membership must match the patch; old values are history, not equality guards.
    """
    match change["kind"]:
        case "value":
            return change["new"]
        case "set":
            if not isinstance(target, (set, frozenset)):
                raise TypeError("A set change requires a set target")
            set_added = change.get("added", set())
            set_removed = change.get("removed", set())
            if set_added & set_removed:
                raise ValueError("A member cannot be both added and removed")
            if set_added & target or not set_removed <= target:
                raise ValueError("Set membership does not match the change")
            return (target - set_removed) | set_added
        case "map":
            if not isinstance(target, Mapping):
                raise TypeError("A mapping change requires a mapping target")
            added = change.get("added", {})
            removed = change.get("removed", {})
            updated = change.get("updated", {})
            if (added.keys() & removed.keys()
                    or added.keys() & updated.keys()
                    or removed.keys() & updated.keys()):
                raise ValueError("Mapping change groups must have disjoint keys")
            if added.keys() & target.keys():
                raise ValueError("An added key already exists")
            if not (removed.keys() | updated.keys()) <= target.keys():
                raise KeyError("A removed or updated key does not exist")
            result = dict(target)
            for key in removed:
                del result[key]
            result.update(added)
            for key, update in updated.items():
                result[key] = apply_change(target[key], update)
            return result
        case _:
            raise ValueError(f"Unknown change kind: {change['kind']!r}")


# Observable data structures
class ObservableValue(Generic[ValueT]):
    def __init__(self, value: ValueT) -> None:
        self._value = value
        self._listeners: list[Callable[[ValueChange[ValueT]], None]] = []

    def get(self) -> ValueT:
        return self._value

    def set(self, value: ValueT) -> None:
        old_value = self._value
        self._value = value
        for listener in tuple(self._listeners):
            listener(ValueChange(kind="value", old=old_value, new=value))

    def listen(self, callback: Callable[[ValueChange[ValueT]], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            self._listeners.remove(callback)

        return unsubscribe


class ObservableDict[K: Hashable, V](Mapping[K, V]):
    """Read-only mapping API; edit through update, replace and discard.

    Every edit emits one MappingChanges describing only what actually changed.
    """

    def __init__(self, items: Mapping[K, V] | None = None) -> None:
        self._items: dict[K, V] = dict(items or {})
        self._listeners: list[Callable[[MappingChanges[K, V, ValueChange[V]]], None]] = []

    # read
    def __getitem__(self, key: K) -> V:
        return self._items[key]

    def __iter__(self) -> Iterator[K]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    # observe
    def listen(
        self, callback: Callable[[MappingChanges[K, V, ValueChange[V]]], None]
    ) -> Callable[[], None]:
        self._listeners.append(callback)

        def unsubscribe() -> None:
            self._listeners.remove(callback)

        return unsubscribe

    def notify(self, change: MappingChanges[K, V, ValueChange[V]]) -> None:
        for callback in tuple(self._listeners):
            callback(change)

    # edit
    def __setitem__(self, key: K, value: V) -> None:
        if key in self._items:
            old_value = self._items[key]
            self._items[key] = value
            self.notify(MappingChanges(kind="map", 
                added={}, 
                removed={}, 
                updated={
                    key: ValueChange(kind="value", old=old_value, new=value)
                }
            ))
        else:
            self._items[key] = value
            self.notify(MappingChanges(kind="map", 
                added={key: value}, 
                removed={}, 
                updated={}
            ))

    def __delitem__(self, key: K) -> None:
        old_value = self._items[key]
        del self._items[key]
        self.notify(MappingChanges(kind="map", 
            added={}, 
            removed={key: old_value}, 
            updated={}
        ))

    def update(self, items: Mapping[K, V]) -> None:
        self._commit({**self._items, **items})

    def replace(self, items: Mapping[K, V]) -> None:
        """Make the contents equal to items, e.g. a freshly computed catalog."""
        self._commit(dict(items))

    def discard(self, *keys: K) -> None:
        self._commit({k: v for k, v in self._items.items() if k not in keys})

    def _commit(self, new: dict[K, V]) -> None:
        old = self._items
        added = {k: v for k, v in new.items() if k not in old}
        removed = {k: v for k, v in old.items() if k not in new}
        updated = {
            k: ValueChange(kind="value", old=old[k], new=v)
            for k, v in new.items()
            if k in old and old[k] != v
        }
        if not (added or removed or updated):
            return  # nothing changed, so nobody is notified
        self._items = new
        self.notify(MappingChanges(kind="map", added=added, removed=removed, updated=updated))