from traits.api import HasTraits, Instance, Dict, Str, Int
from traits.observation.events import (
    DictChangeEvent,
    TraitChangeEvent,
)

class ToyAttributes(HasTraits):
    color = Str("red")
    size = Int(10)


class Bucket(HasTraits):
    toys = Dict(Str, Instance(ToyAttributes))


if __name__ == "__main__":
    bucket = Bucket()

    def on_bucket_change(event):
        if isinstance(event, DictChangeEvent):
            print("DictChangeEvent:")
            print("  Object:", event.object)
            print("  Added:", event.added)
            print("  Removed:", event.removed)

        elif isinstance(event, TraitChangeEvent):
            print("TraitChangeEvent:")
            print("  Attribute:", event.name)
            print("  Object:", event.object)
            print("  Old:", event.old)
            print("  New:", event.new)


    bucket.observe(
        on_bucket_change,
        [
            "toys:items", 
            "toys:items:*"
        ]
    )

    toy = ToyAttributes()

    print("Add car!")
    bucket.toys["car"] = toy

    print("Set car attributes!")
    toy.color = "blue"
    toy.size = 20

    print("Change car color through bucket!")
    bucket.toys["car"].color = "green"

    # Add a new toy "ball" to the bucket
    bucket.toys["ball"] = ToyAttributes(
        color="yellow",
        size=5
    )

    # Replace existing car, in the bucket
    print("Replace car!")
    bucket.toys["car"] = ToyAttributes(
        color="black",
        size=15
    )

    # Remove the toy "car" from the bucket
    print("Remove car!")
    del bucket.toys["car"]

    print("Change car color after removal!")
    toy.color = "orange"  # No notification