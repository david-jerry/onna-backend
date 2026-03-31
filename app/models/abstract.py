from tortoise import fields, models

class BaseModel(models.Model):
    id = fields.UUIDField(pk=True)

    class Meta: # type: ignore
        abstract = True
