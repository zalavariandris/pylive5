# vfxops/lazyclip/core.py

import inspect
from functools import wraps
from collections.abc import Callable
from typing import TypeAlias

from vfxops.image.core import ImageRGBA


Clip: TypeAlias = Callable[[int], ImageRGBA]


def operator_name(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def clipop(op, *, name=None):
    @wraps(op)
    def operator(source: Clip, *args, **kwargs) -> Clip:
        def render(frame: int) -> ImageRGBA:
            return op(source(frame), *args, **kwargs)

        return render

    signature = inspect.signature(op, eval_str=True)
    params = list(signature.parameters.values())

    params[0] = params[0].replace(
        name="source",
        annotation=Clip,
    )

    operator.__signature__ = signature.replace(
        parameters=params,
        return_annotation=Clip,
    )

    operator.__annotations__ = {
        p.name: p.annotation
        for p in params
        if p.annotation is not inspect.Parameter.empty
    }
    operator.__annotations__["return"] = Clip

    operator.__name__ = name or operator_name(op.__name__)
    operator.__qualname__ = operator.__name__

    return operator

def generate_clipops(module):
    operators = {}

    for name in module.__all__:
        op = getattr(module, name)
        wrapped = clipop(op)
        operators[wrapped.__name__] = wrapped

    return operators