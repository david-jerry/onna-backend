from typing import Optional, Type
from slugify import slugify

from tortoise.models import Model


async def generate_unique_slug(
    name: str,
    model: Type[Model],
    exclude_slug: Optional[str] = None,
    slug_field: str = "slug",
) -> str:
    """
    Generate a unique slug for any Tortoise ORM model.

    This utility is designed to be used across different models (Category, Tag, Product, etc.).

    Args:
        name (str): The base name to convert into a slug.
        model (Type[Model]): The Tortoise model class (e.g., Category, Tag).
        exclude_slug (Optional[str]): Current slug to exclude when updating (prevents self-collision).
        slug_field (str): Name of the slug field in the model (default: "slug").

    Returns:
        str: A unique slug.

    Example:
        slug = await generate_unique_slug("Summer Collection", Category)
        slug = await generate_unique_slug("My Product", Product, exclude_slug=current_slug)
    """
    base_slug = slugify(name)
    slug = base_slug
    counter = 1

    while True:
        # Skip check if this is the same slug we're updating
        if slug == exclude_slug:
            break

        # Check existence in database
        exists = await model.filter(**{slug_field: slug}).exists()
        if not exists:
            break

        # Append counter to make it unique
        slug = f"{base_slug}-{counter}"
        counter += 1

    return slug
