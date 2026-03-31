"""
app/models/legislatives.py

Updated Legislatives model with tenure_end_year for automatic
active/past leader filtering.
"""
from tortoise import fields
from app.models.abstract import BaseModel
from app.models.mixins import TimestampMixin


class Legislatives(BaseModel, TimestampMixin):
    name = fields.CharField(max_length=255)
    slug = fields.CharField(max_length=255, unique=True)
    role = fields.CharField(max_length=100)
    short_bio = fields.TextField(null=True)
    office_contact = fields.CharField(max_length=255, null=True)
    task_executing = fields.CharField(max_length=255, null=True)
    facebook = fields.CharField(max_length=255, null=True, unique=True)
    twitter = fields.CharField(max_length=255, null=True, unique=True)
    instagram = fields.CharField(max_length=255, null=True, unique=True)
    linkedin = fields.CharField(max_length=255, null=True, unique=True)
    image_url = fields.CharField(max_length=1500, null=True)
    image_public_id = fields.CharField(max_length=500, null=True)

    tenures: fields.ReverseRelation["LegislativeTenure"]  # type: ignore


    def __str__(self) -> str:
        return self.name

    class Meta:  # type: ignore
        table = "legislatives"
        ordering = ["-created_at"]

class LegislativeTenure(BaseModel, TimestampMixin):
    legislator = fields.ForeignKeyField("models.Legislatives", related_name="tenures")
    start_year = fields.IntField()
    end_year = fields.IntField(null=True)  # New field for tenure end year

    def __str__(self) -> str:
        return f"{self.legislator.name} ({self.start_year} - {self.end_year or 'Present'})"

    class Meta:  # type: ignore
        table = "legislative_tenures"
        ordering = ["-start_year"]
