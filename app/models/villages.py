# app/models/village.py

from tortoise import fields
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin


class Village(BaseModel, TimestampMixin):
    """
    Represents a community village in the LGA.

    Prominent people and important landmarks are stored as JSON arrays
    since they are simple string lists that don't require their own
    relational tables. Natural resources follows the same pattern.

    Image is stored as a Cloudinary URL + public_id pair, consistent
    with the rest of the codebase (Profile, Vendor, BlogImages etc).
    """

    name        = fields.CharField(max_length=255, unique=True)
    slug        = fields.CharField(max_length=255, unique=True)
    population  = fields.IntField(null=True)
    established = fields.DateField(null=True, description="Date or year the village was founded")

    # Rich text fields
    brief_history = fields.TextField(null=True)
    spirituality  = fields.TextField(null=True)


    cultures            = fields.ReverseRelation["Culture"]
    landmarks           = fields.ReverseRelation["Landmark"]
    prominent_persons   = fields.ReverseRelation["ProminentPersons"]
    natural_resources   = fields.ReverseRelation["NaturalResources"]
    current_leader      = fields.OneToOneNullableRelation["CurrentLeader"]
    
    # Cloudinary image — consistent with rest of codebase
    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    # Visibility — staff publish when ready
    is_published = fields.BooleanField(default=False)

    def __str__(self) -> str:
        return self.name

    class Meta:  # type: ignore
        table   = "villages"
        ordering = ["name"]

class Culture(BaseModel, TimestampMixin):
    village = fields.ForeignKeyField("models.Village", related_name="cultures", on_delete=fields.CASCADE)
    title = fields.CharField(max_length=255)
    description = fields.TextField(null=True)

    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    def __str__(self):
        return self.title

    class Meta: # type: ignore
        table = "cultures"
        ordering = ["title"]


class Landmark(BaseModel, TimestampMixin):
    village = fields.ForeignKeyField("models.Village", related_name="landmarks", on_delete=fields.CASCADE)
    title = fields.CharField(max_length=255)
    description = fields.TextField(null=True)

    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    def __str__(self):
        return self.title

    class Meta: # type: ignore
        table = "landmarks"
        ordering = ["title"]


class ProminentPersons(BaseModel, TimestampMixin):
    village = fields.ForeignKeyField("models.Village", related_name="prominent_persons", on_delete=fields.CASCADE)
    name = fields.CharField(max_length=255)
    description = fields.TextField(null=True)

    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    def __str__(self):
        return self.name

    class Meta: # type: ignore
        table = "prominent_persons"
        ordering = ["name"]
        
        
class NaturalResources(BaseModel, TimestampMixin):
    village = fields.ForeignKeyField("models.Village", related_name="natural_resources", on_delete=fields.CASCADE)
    name = fields.CharField(max_length=255)
    description = fields.TextField(null=True)

    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    def __str__(self):
        return self.name

    class Meta: # type: ignore
        table = "natural_resources"
        ordering = ["name"]


class CurrentLeader(BaseModel, TimestampMixin):
    village = fields.OneToOneField("models.Village", related_name="current_leader", on_delete=fields.CASCADE)
    name = fields.CharField(max_length=255)
    title = fields.CharField(max_length=255, null=True)
    description = fields.TextField(null=True)

    image           = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    def __str__(self):
        return self.name

    class Meta: # type: ignore
        table = "current_leader"
        ordering = ["name"]