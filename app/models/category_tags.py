from tortoise import fields
from tortoise.manager import Manager
from tortoise.queryset import QuerySet

from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from app.models.products import Products


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------

class TagManager(Manager):
    """
    Default manager for Tag.
    Provides helpers to fetch related products through the M2M relationship.
    """

    def get_queryset(self) -> QuerySet:
        return super().get_queryset()

    async def get_products_by_slug(self, tag_slug: str) -> list:
        """
        Fetch all published products that carry the tag with the given slug.

        Usage:
            products = await Tag.objects.get_products_by_slug("summer")
        """
        tag = await self.get_queryset().filter(slug=tag_slug).get_or_none()
        if not tag:
            return []
        return await tag.products.filter(is_published=True).all()  # type: ignore

    async def get_products_for_tag(self, tag: "Tag") -> list:  # type: ignore # noqa: F821
        """
        Fetch all published products for an already-fetched Tag instance.

        Usage:
            tag = await Tag.objects.get(slug="summer")
            products = await Tag.objects.get_products_for_tag(tag)
        """
        return await tag.products.filter(is_published=True).all()  # type: ignore


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class Category(BaseModel, TimestampMixin):
    """
    Flat category model — no nesting, no parent FK.
    Products reference a category via ForeignKey on the Products model.
    """
    name = fields.CharField(max_length=100, unique=True)
    slug = fields.CharField(max_length=120, unique=True)
    description = fields.TextField(null=True)

    # Reverse FK — products that belong to this category
    # prefetch_related("products") to load all in one extra SELECT
    products: fields.ReverseRelation["Products"]

    async def get_products(self) -> list:
        """Returns all published products in this category."""
        return await self.products.filter(is_published=True).all()  # type: ignore

    def __str__(self):
        return self.name

    class Meta:  # type: ignore
        table = "categories"
        # No custom manager — flat categories have no status flag to scope
        # around. Simple .all() / .filter() is all you need here.


class Tag(BaseModel, TimestampMixin):
    name = fields.CharField(max_length=50, unique=True)
    slug = fields.CharField(max_length=120, unique=True)

    # Reverse M2M — populated via Products.tags M2M declaration
    # Always use prefetch_related("tags") / prefetch_related("products") for these
    products: fields.ManyToManyRelation["Products"]

    # Custom manager with product-lookup helpers
    objects = TagManager()

    async def get_products(self) -> list:
        """
        Instance-level shortcut. Returns published products for this tag.
        For lookups by slug without an instance, use Tag.objects.get_products_by_slug().
        """
        return await self.products.filter(is_published=True).all()  # type: ignore

    def __str__(self):
        return self.name

    class Meta:  # type: ignore
        table = "tags"
