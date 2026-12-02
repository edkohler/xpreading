from django.test import TestCase, override_settings
from django.urls import reverse

from .models import (
    Author,
    AwardLevel,
    Book,
    BookCategory,
    Category,
    CategoryRedirect,
    Illustrator,
)


@override_settings(SITEMAP_DOMAIN="xpreading.com")
class SitemapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.category = Category.objects.create(name="Caldecott Medal")
        cls.author = Author.objects.create(first_name="Jane", last_name="Doe")
        cls.illustrator = Illustrator.objects.create(first_name="Sam", last_name="Lee")
        cls.lonely_author = Author.objects.create(first_name="No", last_name="Books")
        cls.book = Book.objects.create(
            title="A Test Book", author=cls.author, illustrator=cls.illustrator
        )
        cls.book2 = Book.objects.create(title="Another Test Book", author=cls.author)
        BookCategory.objects.create(book=cls.book, category=cls.category, year=2024)
        cls.one_book_author = Author.objects.create(
            first_name="Solo", last_name="Writer"
        )
        Book.objects.create(title="Only One", author=cls.one_book_author)

    def test_sitemap_lists_public_pages(self):
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        base = "https://xpreading.com"
        self.assertIn(f"<loc>{base}/</loc>", body)
        self.assertIn(f"<loc>{base}/about/</loc>", body)
        self.assertIn(f"<loc>{base}/book_lists/</loc>", body)
        self.assertIn(f"<loc>{base}/categories/{self.category.slug}/</loc>", body)
        self.assertIn(f"<loc>{base}/book/{self.book.slug}/</loc>", body)
        self.assertIn(f"<loc>{base}/author/jane-doe/</loc>", body)
        self.assertIn(f"<loc>{base}/illustrator/{self.illustrator.id}/</loc>", body)

    def test_sitemap_skips_authors_without_books_and_private_pages(self):
        body = self.client.get("/sitemap.xml").content.decode()
        self.assertNotIn(f"/author/{self.lonely_author.slug}/<", body)
        self.assertNotIn(f"/author/{self.one_book_author.slug}/<", body)
        self.assertNotIn("/my-books/", body)
        self.assertNotIn("/admin/", body)

    def test_robots_txt_points_to_sitemap(self):
        response = self.client.get(reverse("robots_txt"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain")
        self.assertIn(
            "Sitemap: https://xpreading.com/sitemap.xml", response.content.decode()
        )


class AuthorSlugTests(TestCase):
    def test_slug_transliterates_non_ascii_names(self):
        cases = {
            ("Pam Muñoz", "Ryan"): "pam-munoz-ryan",
            ("Øyvind", "Torseter"): "oyvind-torseter",
            ("Ngũgĩ wa", "Thiong'o"): "ngugi-wa-thiongo",
            ("曹", "文轩"): "cao-wen-xuan",
            ("Matt de la", "Peña"): "matt-de-la-pena",
        }
        for (first, last), expected in cases.items():
            author = Author.objects.create(first_name=first, last_name=last)
            self.assertEqual(author.slug, expected)

    def test_same_first_and_last_name_uses_one_name(self):
        author = Author.objects.create(first_name="Avi", last_name="Avi")
        self.assertEqual(author.slug, "avi")

    def test_name_with_no_letters_falls_back(self):
        author = Author.objects.create(first_name="?", last_name="!")
        self.assertEqual(author.slug, "author")

    def test_duplicate_names_get_numbered(self):
        a = Author.objects.create(first_name="Jane", last_name="Doe")
        b = Author.objects.create(first_name="Jane", last_name="Doe")
        c = Author.objects.create(first_name="Jané", last_name="Doe")
        self.assertEqual(
            [a.slug, b.slug, c.slug], ["jane-doe", "jane-doe-2", "jane-doe-3"]
        )

    def test_renaming_keeps_slug(self):
        a = Author.objects.create(first_name="Jane", last_name="Doe")
        a.last_name = "Smith"
        a.save()
        a.refresh_from_db()
        self.assertEqual(a.slug, "jane-doe")

    def test_author_page_served_at_slug(self):
        author = Author.objects.create(first_name="Zoë", last_name="Pérez")
        Book.objects.create(title="Book One", author=author)
        response = self.client.get("/author/zoe-perez/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Zoë Pérez")
        self.assertEqual(self.client.get(f"/author/{author.id}/").status_code, 404)


@override_settings(SITEMAP_DOMAIN="xpreading.com")
class MetaTagTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        winner = AwardLevel.objects.create(name="Winner", order=1)
        honor = AwardLevel.objects.create(name="Honor", order=2)
        cls.category = Category.objects.create(
            name="Newbery Medal", min_age=8, max_age=14
        )
        cls.author = Author.objects.create(first_name="Varian", last_name="Johnson")
        cls.book = Book.objects.create(title="Twins", author=cls.author, page_count=256)
        cls.book2 = Book.objects.create(
            title="The Parker Inheritance", author=cls.author
        )
        BookCategory.objects.create(
            book=cls.book, category=cls.category, year=2021, award_level=honor
        )
        BookCategory.objects.create(
            book=cls.book2, category=cls.category, year=1999, award_level=winner
        )

    def head(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_category_page(self):
        html = self.head("/categories/newbery-medal/")
        self.assertIn(
            "<title>Newbery Medal Winners &amp; Honor Books, 1999–2021 | XP Reading</title>",
            html,
        )
        self.assertIn(
            "All 2 books on the Newbery Medal list from 1999–2021 for ages 8–14", html
        )
        self.assertIn(
            '<link rel="canonical" href="https://xpreading.com/categories/newbery-medal/">',
            html,
        )
        self.assertIn(
            '<meta property="og:url" content="https://xpreading.com/categories/newbery-medal/">',
            html,
        )
        self.assertIn(
            '<meta property="og:title" content="Newbery Medal Winners &amp; Honor Books',
            html,
        )

    def test_book_page(self):
        html = self.head(f"/book/{self.book.slug}/")
        self.assertIn(
            "<title>Twins by Varian Johnson - Newbery Medal Honor, 2021 | XP Reading</title>",
            html,
        )
        self.assertIn(
            'content="Twins by Varian Johnson: Honor, Newbery Medal 2021. 256 pages.',
            html,
        )
        self.assertIn('<meta property="og:type" content="book">', html)

    def test_author_page(self):
        html = self.head("/author/varian-johnson/")
        self.assertIn(
            "<title>Varian Johnson Books: 2 Award-Winning Books | XP Reading</title>",
            html,
        )
        self.assertIn("2 award-listed books by Varian Johnson, including", html)

    def test_canonical_drops_query_string(self):
        html = self.head("/author/varian-johnson/?page=1&utm_source=x")
        self.assertIn(
            '<link rel="canonical" href="https://xpreading.com/author/varian-johnson/">',
            html,
        )

    def test_static_page_and_default_og_image(self):
        html = self.head("/about/")
        self.assertIn(
            "<title>About XP Reading - Reading Challenges for Strong Young Readers</title>",
            html,
        )
        self.assertIn('<meta property="og:image" content="https://', html)
        self.assertNotIn("Track your award winning book reading progress.", html)

    def test_404_has_no_canonical(self):
        response = self.client.get("/categories/no-such-list/")
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, 'rel="canonical"', status_code=404)


class CategoryRedirectTests(TestCase):
    def test_old_slug_redirects_permanently(self):
        category = Category.objects.create(name="Newbery Medal", slug="newbery-medal")
        CategoryRedirect.objects.create(old_slug="newberry-medal", category=category)
        response = self.client.get("/categories/newberry-medal/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/categories/newbery-medal/")

    def test_newbery_data_migration(self):
        import importlib

        from django.apps import apps as global_apps

        migration = importlib.import_module(
            "pages.migrations.0028_categoryredirect_newbery"
        )
        cat = Category.objects.create(
            name="Newberry Medal",
            slug="newberry-medal",
            description=(
                "The Newbery Medal (spelled 'Newbery'; this category's name has an "
                "extra 'r'), given since 1922, honors American children's books."
            ),
        )
        other = Category.objects.create(name="Caldecott Medal")
        migration.fix_newbery_spelling(global_apps, None)
        cat.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((cat.name, cat.slug), ("Newbery Medal", "newbery-medal"))
        self.assertEqual(
            cat.description,
            "The Newbery Medal, given since 1922, honors American children's books.",
        )
        self.assertEqual(
            CategoryRedirect.objects.get(old_slug="newberry-medal").category, cat
        )
        self.assertEqual(other.name, "Caldecott Medal")
