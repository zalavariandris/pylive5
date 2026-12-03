"""
usage:
```
from abc import abstractmethod
from qtpy.QtCore import QObject

class MyABCClass(QObject, metaclass=AbstractQObjectMeta):
    @abstractmethod
    def my_abc_method(self) -> None:
        pass
```


"""

from abc import ABCMeta, abstractmethod
from typing import Any
from qtpy.QtCore import QObject


class AbstractQObjectMeta(ABCMeta, type(QObject)):
    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        if cls.__abstractmethods__:
            names = ", ".join(sorted(cls.__abstractmethods__))
            raise TypeError(
                f"Cannot instantiate {cls.__name__}; implement: {names}"
            )
        return super().__call__(*args, **kwargs)
    