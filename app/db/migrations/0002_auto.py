from tortoise import migrations
from tortoise.migrations import operations as ops
from tortoise.fields.base import OnDelete
from uuid import uuid4
from tortoise import fields

class Migration(migrations.Migration):
    dependencies = [('models', '0001_auto')]

    initial = False

    operations = [
        ops.CreateModel(
            name='Village',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('name', fields.CharField(unique=True, max_length=255)),
                ('slug', fields.CharField(unique=True, max_length=255)),
                ('population', fields.IntField(null=True)),
                ('established', fields.DateField(null=True, description='Date or year the village was founded')),
                ('brief_history', fields.TextField(null=True, unique=False)),
                ('spirituality', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
                ('is_published', fields.BooleanField(default=False)),
            ],
            options={'table': 'villages', 'app': 'models', 'pk_attr': 'id', 'table_description': 'Represents a community village in the LGA.'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
        ops.CreateModel(
            name='Culture',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('village', fields.ForeignKeyField('models.Village', source_field='village_id', db_constraint=True, to_field='id', related_name='cultures', on_delete=OnDelete.CASCADE)),
                ('title', fields.CharField(max_length=255)),
                ('description', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
            ],
            options={'table': 'cultures', 'app': 'models', 'pk_attr': 'id'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
        ops.CreateModel(
            name='CurrentLeader',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('village', fields.OneToOneField('models.Village', source_field='village_id', db_constraint=True, to_field='id', related_name='current_leader', on_delete=OnDelete.CASCADE)),
                ('name', fields.CharField(max_length=255)),
                ('title', fields.CharField(null=True, max_length=255)),
                ('description', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
            ],
            options={'table': 'current_leader', 'app': 'models', 'pk_attr': 'id'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
        ops.CreateModel(
            name='Landmark',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('village', fields.ForeignKeyField('models.Village', source_field='village_id', db_constraint=True, to_field='id', related_name='landmarks', on_delete=OnDelete.CASCADE)),
                ('title', fields.CharField(max_length=255)),
                ('description', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
            ],
            options={'table': 'landmarks', 'app': 'models', 'pk_attr': 'id'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
        ops.CreateModel(
            name='NaturalResources',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('village', fields.ForeignKeyField('models.Village', source_field='village_id', db_constraint=True, to_field='id', related_name='natural_resources', on_delete=OnDelete.CASCADE)),
                ('name', fields.CharField(max_length=255)),
                ('description', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
            ],
            options={'table': 'natural_resources', 'app': 'models', 'pk_attr': 'id'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
        ops.CreateModel(
            name='ProminentPersons',
            fields=[
                ('id', fields.UUIDField(primary_key=True, default=uuid4, unique=True, db_index=True)),
                ('created_at', fields.DatetimeField(null=True, auto_now=False, auto_now_add=True)),
                ('modified_at', fields.DatetimeField(null=True, auto_now=True, auto_now_add=False)),
                ('village', fields.ForeignKeyField('models.Village', source_field='village_id', db_constraint=True, to_field='id', related_name='prominent_persons', on_delete=OnDelete.CASCADE)),
                ('name', fields.CharField(max_length=255)),
                ('description', fields.TextField(null=True, unique=False)),
                ('image', fields.CharField(null=True, max_length=1500)),
                ('image_public_id', fields.CharField(null=True, max_length=500)),
            ],
            options={'table': 'prominent_persons', 'app': 'models', 'pk_attr': 'id'},
            bases=['BaseModel', 'TimestampMixin'],
        ),
    ]
