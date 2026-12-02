from django.db import migrations, models
from django.db.models import Count
from django.utils.text import slugify
from unidecode import unidecode


def full_name(first, last):
    first, last = (first or "").strip(), (last or "").strip()
    if first.lower() == last.lower():
        return first
    return f"{first} {last}".strip()


def fill_author_slugs(apps, schema_editor):
    Author = apps.get_model("pages", "Author")
    taken = set()
    # Authors with the most books get the plain slug when two names collide.
    authors = Author.objects.annotate(n_books=Count("books")).order_by("-n_books", "id")
    for author in authors.iterator():
        base = (
            slugify(unidecode(full_name(author.first_name, author.last_name)))[
                :100
            ].strip("-")
            or "author"
        )
        slug, n = base, 2
        while slug in taken:
            slug = f"{base}-{n}"
            n += 1
        taken.add(slug)
        Author.objects.filter(pk=author.pk).update(slug=slug)


class Migration(migrations.Migration):

    dependencies = [
        ("pages", "0026_bibliocommons_lookup"),
    ]

    operations = [
        migrations.AddField(
            model_name="author",
            name="slug",
            field=models.SlugField(
                max_length=120, null=True, blank=True, db_index=False
            ),
        ),
        migrations.RunPython(fill_author_slugs, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="author",
            name="slug",
            field=models.SlugField(max_length=120, unique=True, blank=True),
        ),
    ]
