import re

import django.db.models.deletion
from django.db import migrations, models

# The intro text some categories carry, e.g.
# "The Newbery Medal (spelled 'Newbery'; this category's name has an extra 'r'), ..."
SPELLING_NOTE = re.compile(r"\s*\(spelled [^;)]*Newbery[^;)]*;[^)]*\)", re.IGNORECASE)


def fix_newbery_spelling(apps, schema_editor):
    """Rename 'Newberry' categories to 'Newbery' and keep the old URLs working."""
    Category = apps.get_model("pages", "Category")
    CategoryRedirect = apps.get_model("pages", "CategoryRedirect")

    for category in Category.objects.filter(
        models.Q(name__icontains="newberry") | models.Q(slug__icontains="newberry")
    ):
        new_name = re.sub("newberry", "Newbery", category.name, flags=re.IGNORECASE)
        new_slug = category.slug.replace("newberry", "newbery")
        clash = Category.objects.exclude(pk=category.pk).filter(
            models.Q(name=new_name) | models.Q(slug=new_slug)
        )
        if clash.exists():
            print(f"\n  Skipped '{category.name}': '{new_name}' already exists.")
            continue

        old_slug = category.slug
        category.name = new_name
        category.slug = new_slug
        category.description = SPELLING_NOTE.sub("", category.description or "")
        category.save(update_fields=["name", "slug", "description"])
        if old_slug != new_slug:
            CategoryRedirect.objects.update_or_create(
                old_slug=old_slug, defaults={"category": category}
            )


class Migration(migrations.Migration):

    dependencies = [
        ("pages", "0027_author_slug"),
    ]

    operations = [
        migrations.CreateModel(
            name="CategoryRedirect",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("old_slug", models.SlugField(max_length=256, unique=True)),
                (
                    "category",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="old_slugs",
                        to="pages.category",
                    ),
                ),
            ],
        ),
        migrations.RunPython(fix_newbery_spelling, migrations.RunPython.noop),
    ]
