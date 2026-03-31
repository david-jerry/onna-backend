from tortoise import fields
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin

class Blog(BaseModel, TimestampMixin):
    title = fields.CharField(max_length=255, unique=True)
    content = fields.TextField()
    slug = fields.CharField(max_length=255, unique=True)
    author = fields.ForeignKeyField("models.User", related_name="blogs")
    published = fields.BooleanField(default=False)
    featured = fields.BooleanField(default=False)

    images = fields.ReverseRelation["BlogImages"]

    def __str__(self):
        return self.title

    class Meta: # type: ignore
        table = "blogs"
        ordering = ["-created_at"]

class BlogImages(BaseModel, TimestampMixin):
    blog = fields.ForeignKeyField("models.Blog", related_name="images")
    image_url = fields.CharField(max_length=1500)
    image_public_id = fields.CharField(max_length=500)

    class Meta: # type: ignore
        table = "blog_images"
        ordering = ["-created_at"]

