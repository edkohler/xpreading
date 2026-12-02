"""
Page titles, meta descriptions and Open Graph data for public pages.

Detail views (category, book, author, illustrator) call the helpers below and
put the result in their template context as ``meta_title``,
``meta_description``, ``og_type`` and ``og_image``. Fixed pages get their
text from ``STATIC_PAGE_SEO`` through the ``pages.context_processors.seo``
context processor. ``templates/_base.html`` renders all of it.
"""

from django.utils.text import Truncator, slugify
from unidecode import unidecode

SITE_NAME = "XP Reading"
DESCRIPTION_LENGTH = 160
TITLE_LENGTH = 70

DEFAULT_TITLE = "XP Reading - Award-Winning Book Lists & Reading Challenges for Kids"
DEFAULT_DESCRIPTION = (
    "Award-winning book lists for strong young readers. Pick a list, find the "
    "books at your library, and earn XP for every book you finish."
)

# url name -> (title, description)
STATIC_PAGE_SEO = {
    "home": (
        DEFAULT_TITLE,
        "Read the Newbery, Caldecott and 190+ other award book lists. Find each "
        "book at your library and earn XP for every book and list you finish.",
    ),
    "award_year_list": (
        "Award-Winning Children's Book Lists by Award and Year | XP Reading",
        "Browse every award book list on XP Reading, from the Newbery and "
        "Caldecott to state reader's choice awards, one year at a time.",
    ),
    "most_completed_books": (
        "Top 100 Most-Read Award-Winning Kids' Books | XP Reading",
        "The 100 award-winning books XP Reading readers have finished most. "
        "See what other strong young readers are reading next.",
    ),
    "about": (
        "About XP Reading - Reading Challenges for Strong Young Readers",
        "XP Reading turns award-winning book lists into reading challenges for "
        "kids who read above their age. Learn how lists, libraries and XP work.",
    ),
    "library_list": (
        "Choose Your Libraries | XP Reading",
        "Pick your local libraries so every XP Reading book page links straight "
        "to your library's catalog.",
    ),
}


def describe(text):
    """Collapse whitespace and trim to a meta-description length."""
    text = " ".join(str(text).split())
    return Truncator(text).chars(DESCRIPTION_LENGTH)


def with_site_name(title):
    return f"{title} | {SITE_NAME}"


def name_slug(name, fallback):
    """ASCII slug for a person's name: 'Zoë Pérez' -> 'zoe-perez'.

    unidecode transliterates letters that slugify() would otherwise drop
    ('Øyvind' -> 'oyvind', '曹文轩' -> 'cao-wen-xuan').
    """
    return slugify(unidecode(name or ""))[:100].strip("-") or fallback


def _year_span(years):
    years = sorted(set(years))
    if not years:
        return ""
    if years[0] == years[-1]:
        return str(years[0])
    return f"{years[0]}–{years[-1]}"


def _award_noun(level_names):
    """Describe which kinds of entries a list has, e.g. 'Winners & Honor Books'."""
    names = {(n or "Nominee").lower() for n in level_names}
    has_winner = "winner" in names
    if has_winner and "honor" in names:
        return "Winners & Honor Books"
    if has_winner and "nominee" in names:
        return "Winners & Nominees"
    if has_winner and len(names) == 1:
        return "Winners"
    return "Book List"


def category_seo(category, book_categories):
    """book_categories: BookCategory rows for this category, award_level loaded."""
    book_categories = list(book_categories)
    years = [bc.year for bc in book_categories]
    span = _year_span(years)
    noun = _award_noun(
        bc.award_level.name if bc.award_level else None for bc in book_categories
    )
    count = len({bc.book_id for bc in book_categories})

    title = f"{category.name} {noun}"
    if span:
        title = f"{title}, {span}"

    ages = ""
    if category.min_age and category.max_age:
        ages = f" for ages {category.min_age}–{category.max_age}"

    if span and "–" in span:
        when = f" from {span}"
    elif span:
        when = f" for {span}"
    else:
        when = ""

    if count:
        description = (
            f"All {count} book{'s' if count != 1 else ''} on the {category.name} "
            f"list{when}{ages}, year by year. Find them at your library and track "
            "your reading on XP Reading."
        )
    else:
        description = (
            f"The {category.name} book list{ages}. Find the books at your "
            "library and track your reading on XP Reading."
        )
    return {
        "meta_title": with_site_name(title),
        "meta_description": describe(description),
        "og_type": "website",
    }


def book_seo(book, book_categories):
    """book_categories: this book's BookCategory rows with category and award_level."""
    author = book.author.full_name
    awards = sorted(
        book_categories,
        key=lambda bc: (bc.award_level.order if bc.award_level else 99, -bc.year),
    )
    base_title = f"{book.title} by {author}"
    title = base_title
    if awards:
        top = awards[0]
        level = top.award_level.name if top.award_level else "Nominee"
        candidate = f"{base_title} - {top.category.name} {level}, {top.year}"
        if len(with_site_name(candidate)) <= TITLE_LENGTH:
            title = candidate

    parts = [f"{book.title} by {author}"]
    if book.illustrator_id and book.illustrator.full_name:
        parts[0] += f", illustrated by {book.illustrator.full_name}"
    if awards:
        top = awards[0]
        level = top.award_level.name if top.award_level else "Nominee"
        award_text = f"{level}, {top.category.name} {top.year}"
        others = len(awards) - 1
        if others:
            award_text += f", plus {others} more award list{'s' if others != 1 else ''}"
        parts.append(award_text)
    sentence = ": ".join(parts) + "."
    if book.page_count:
        sentence += f" {book.page_count} pages."
    sentence += " Find it at your library and earn XP for reading it."

    return {
        "meta_title": with_site_name(title),
        "meta_description": describe(sentence),
        "og_type": "book",
        "og_image": book.image.url if book.image else "",
    }


def person_seo(name, books, total, illustrated=False):
    """Author or illustrator page. books: a few Book objects to name."""
    word = "book" if total == 1 else "books"
    if illustrated:
        title = f"Books Illustrated by {name}"
        lead = f"{total} award-listed {word} illustrated by {name}"
    else:
        title = f"{name} Books: {total} Award-Winning {word.title()}"
        lead = f"{total} award-listed {word} by {name}"
    titles = [b.title for b in books[:2]]
    if titles:
        lead += ", including " + " and ".join(titles)
    description = (
        f"{lead}. Find them at your library and track your reading on XP Reading."
    )
    first_cover = next((b.image.url for b in books if b.image), "")
    return {
        "meta_title": with_site_name(title),
        "meta_description": describe(description),
        "og_type": "profile",
        "og_image": first_cover,
    }
