import csv
import json
import os
import re
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import logging
import traceback

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import transaction, models
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import Http404, get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils.text import slugify
from django.utils.timezone import now, timedelta
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView
from django.core.cache import cache
from django.views.decorators.cache import cache_page

import unicodedata
import unidecode

import time

import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from django.views.decorators.http import require_http_methods

from .services import (
    AmazonBookMatcher,
    BookDataEnricher,
)  # , get_books_needing_enrichment


from .forms import BookCategoryForm
from .recommendations import suggest_books
from .seo import book_seo, category_seo, person_seo
from .models import (
    Author,
    AwardLevel,
    AwardYearLike,
    Book,
    BookCategory,
    Category,
    CategoryRedirect,
    Illustrator,
    Library,
    UserBook,
    UserBookCategory,
    UserFavoriteLibrary,
)

from .upload_utils import (
    validate_upload_file,
    cache_existing_books,
    cache_existing_authors,
    cache_existing_illustrators,
    process_batch,
)

logger = logging.getLogger(__name__)


class HomePageView(TemplateView):
    template_name = "pages/home.html"


class AboutPageView(TemplateView):
    template_name = "pages/about.html"


# for google adsense
def ads_txt(request):
    # Replace with your actual publisher ID provided by AdSense/AdMob
    lines = [
        "google.com, pub-0817194908454952, DIRECT, f08c47fec0942fa0",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")


def robots_txt(request):
    lines = [
        "User-agent: *",
        "Disallow: /admin/",
        "Disallow: /accounts/",
        "Disallow: /data/",
        "Disallow: /my-books/",
        "Disallow: /my-award-lists/",
        "Disallow: /my-to-read-list/",
        "Disallow: /scrape-books/",
        "Disallow: /search/autocomplete/",
        "",
        f"Sitemap: https://{settings.SITEMAP_DOMAIN}/sitemap.xml",
    ]
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain")


@login_required
def profile_view(request):
    return render(request, "account/profile.html", {"user": request.user})


def category_detail(request, slug):
    category = Category.objects.filter(slug=slug).first()
    if category is None:
        old = CategoryRedirect.objects.select_related("category").filter(old_slug=slug).first()
        if old is None:
            raise Http404("No category matches the given query.")
        return redirect("category_detail", slug=old.category.slug, permanent=True)
    books = (
        BookCategory.objects.filter(category=category)
        .select_related("book", "book__author", "award_level")
        .order_by("-year", "award_level")
    )

    # Get the UserBook objects for the current user
    user_completed_books = set()
    if request.user.is_authenticated:
        user_completed_books = set(
            UserBook.objects.filter(user=request.user, completed=True).values_list(
                "book_id", flat=True
            )
        )

    books_by_year = defaultdict(list)
    for book_category in books:
        if book_category.id and book_category.book:
            books_by_year[book_category.year].append(
                {
                    "book_category": book_category,
                    "completed": book_category.book.id in user_completed_books,
                }
            )

    # Years of this category the user has liked (for the like/unlike buttons)
    liked_years = set()
    if request.user.is_authenticated:
        liked_years = set(
            AwardYearLike.objects.filter(
                user=request.user, category=category
            ).values_list("year", flat=True)
        )

    # Data for each year's like/unlike button (the partial expects category id)
    year_awards = {
        year: {"category": category.id, "year": year, "liked": year in liked_years}
        for year in books_by_year
    }

    context = {
        "category": category,
        "books_by_year": dict(books_by_year),
        "year_awards": year_awards,
        **category_seo(category, books),
    }
    return render(request, "pages/category_detail.html", context)


@login_required
def mark_book_read(request, book_id):
    book = get_object_or_404(Book, id=book_id)
    UserBook.objects.get_or_create(
        user=request.user, book=book, defaults={"completed": True}
    )

    # Also mark the UserBookCategory as completed if it exists
    book_categories = BookCategory.objects.filter(book=book)
    for book_category in book_categories:
        UserBookCategory.objects.get_or_create(
            user=request.user, book_category=book_category, defaults={"completed": True}
        )

    html = render_to_string(
        "pages/partials/book_read_button.html",
        {"book": book, "completed": True, "user": request.user},
        request=request,
    )
    return HttpResponse(html)


@login_required
def mark_book_unread(request, book_id):
    book = get_object_or_404(Book, id=book_id)
    UserBook.objects.filter(user=request.user, book=book).delete()

    # Also mark the UserBookCategory as not completed
    book_categories = BookCategory.objects.filter(book=book)
    UserBookCategory.objects.filter(
        user=request.user, book_category__in=book_categories
    ).update(completed=False)

    html = render_to_string(
        "pages/partials/book_read_button.html",
        {"book": book, "completed": False, "user": request.user},
        request=request,
    )
    return HttpResponse(html)


def completed_books_lookup(books_to_list):
    cache_key = f"completed_books_{books_to_list}"
    result = cache.get(cache_key)

    if result is None:
        result = list(
            Book.objects.filter(userbook__isnull=False)
            .annotate(user_count=Count("userbook"))
            .order_by("-user_count")[:books_to_list]
        )
        # Cache for 1 hour
        cache.set(cache_key, result, 3600)

    return result


def popular_categories_lookup(categories_to_list, books_per_category=12, books_per_slide=4):
    # v3: each category carries `.book_slides` (lists of books) for the homepage carousels
    cache_key = f"popular_categories_v3_{categories_to_list}"
    result = cache.get(cache_key)

    if result is None:
        result = list(
            Category.objects.annotate(
                user_count=Count("bookcategory__userbookcategory__user", distinct=True)
            )
            .filter(user_count__gt=0)
            .order_by("-user_count", "name")[:categories_to_list]
        )
        # Most recent books first, top award level first within a year
        for category in result:
            books, seen = [], set()
            for bc in (
                BookCategory.objects.filter(category=category)
                .select_related("book")
                .order_by("-year", F("award_level__order").asc(nulls_last=True))
            ):
                if bc.book_id not in seen:
                    seen.add(bc.book_id)
                    books.append(bc.book)
                if len(books) >= books_per_category:
                    break
            category.book_slides = [
                books[k : k + books_per_slide]
                for k in range(0, len(books), books_per_slide)
            ]
        # Cache for 1 hour
        cache.set(cache_key, result, 3600)

    return result


@cache_page(60 * 60)  # Cache for an hour
def most_completed_books_view(request):
    most_completed_books = completed_books_lookup(100)
    return render(
        request,
        "pages/most_completed_books.html",
        {"most_completed_books": most_completed_books},
    )


@cache_page(60 * 360)
def category_list_sorted_by_year(request):
    categories = Category.objects.all().prefetch_related(
        "bookcategory_set__book", "bookcategory_set__award_level"
    )
    completed_books = completed_books_lookup(10)
    popular_categories = popular_categories_lookup(10)

    # Organize categories by year in descending order
    sorted_categories = {}
    for category in categories:
        book_categories = category.bookcategory_set.all().order_by("-year")
        sorted_categories[category] = book_categories

    context = {
        "sorted_categories": sorted_categories,
        "completed_books": completed_books,
        "popular_categories": popular_categories,
    }

    return render(request, "pages/homepage.html", context)


def _annotate_completed(user, books):
    """Set book.completed on each book for the user's read status."""
    books = list(books)
    completed_ids = set()
    if user.is_authenticated and books:
        completed_ids = set(
            UserBook.objects.filter(
                user=user, completed=True, book__in=books
            ).values_list("book_id", flat=True)
        )
    for b in books:
        b.completed = b.id in completed_ids
    return books


def book_detail(request, book_slug):
    book = get_object_or_404(Book, slug=book_slug)
    categories = BookCategory.objects.filter(book=book).select_related(
        "category", "award_level"
    )
    user_book_categories = (
        UserBookCategory.objects.filter(
            user=request.user, book_category__in=categories
        ).values_list("book_category_id", flat=True)
        if request.user.is_authenticated
        else []
    )
    libraries = Library.objects.all()

    # Precompute completed status for the first category
    first_category = categories[0] if categories else None
    first_category_completed = (
        first_category.id in user_book_categories if first_category else False
    )

    favorite_libraries = []
    other_libraries = []

    other_books_by_author = _annotate_completed(
        request.user,
        Book.objects.filter(author=book.author).exclude(id=book.id).order_by("title"),
    )

    if request.user.is_authenticated:
        favorite_library_ids = UserFavoriteLibrary.objects.filter(
            user=request.user
        ).values_list("library_id", flat=True)

        favorite_libraries = Library.objects.filter(id__in=favorite_library_ids)
        other_libraries = Library.objects.exclude(id__in=favorite_library_ids)

        # Retrieve the UserBook for this user and book, if it exists
        user_book = UserBook.objects.filter(user=request.user, book=book).first()
    else:
        other_libraries = Library.objects.all()
        user_book = None

    context = {
        "book": book,
        "categories": categories,
        "user_book_categories": user_book_categories,
        "first_category": first_category,
        "first_category_completed": first_category_completed,
        "libraries": libraries,
        "favorite_libraries": favorite_libraries,
        "user_book": user_book,
        "other_books_by_author": other_books_by_author,
        **book_seo(book, categories),
    }
    return render(request, "pages/book_detail.html", context)


@login_required
def toggle_read_status(request, book_category_id):
    book_category = get_object_or_404(BookCategory, id=book_category_id)
    data = json.loads(request.body)
    completed = data.get("completed", False)

    # Update or create both UserBook and UserBookCategory
    user_book, _ = UserBook.objects.get_or_create(
        user=request.user, book=book_category.book, defaults={"completed": completed}
    )
    user_book.completed = completed
    user_book.save()

    user_book_category, _ = UserBookCategory.objects.get_or_create(
        user=request.user,
        book_category=book_category,
        defaults={"completed": completed},
    )
    user_book_category.completed = completed
    user_book_category.save()

    return JsonResponse({"completed": completed})


@login_required
def toggle_read_status_htmx(request, book_id):
    book = get_object_or_404(Book, id=book_id)
    user_book, created = UserBook.objects.get_or_create(user=request.user, book=book)
    user_book.completed = not user_book.completed
    user_book.save()

    context = {
        "book": book,
        "completed": user_book.completed,
    }
    print("Rendering response with completed =", context["completed"])

    return render(request, "pages/partials/book_read_button.html", context)


class BooksByCategoryView(LoginRequiredMixin, TemplateView):
    template_name = "pages/user_books_by_category.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        # Get completed books directly from UserBook
        user_completed_books = set(
            UserBook.objects.filter(user=user, completed=True).values_list(
                "book_id", flat=True
            )
        )
        # Filter categories based on AwardYearLike for the user
        liked_awards = AwardYearLike.objects.filter(user=user)
        categories = Category.objects.filter(
            id__in=liked_awards.values_list("category_id", flat=True)
        ).order_by("name")

        books_by_category = {}
        for category in categories:
            books_by_year = {}

            # Filter BookCategory to only include years liked by the user
            liked_years = liked_awards.filter(category=category).values_list(
                "year", flat=True
            )
            book_categories = (
                BookCategory.objects.filter(category=category, year__in=liked_years)
                .select_related("book", "book__author", "award_level")
                # Within each year: award level first (winners before honors;
                # books with no level, i.e. nominees, last), then author last name
                .order_by(
                    "-year",
                    F("award_level__order").asc(nulls_last=True),
                    "book__author__last_name",
                    "book__author__first_name",
                    "book__title",
                )
            )

            # Group by year
            for book_category in book_categories:
                year = book_category.year
                if year not in books_by_year:
                    books_by_year[year] = {
                        "total_books": 0,
                        "read_books": 0,
                        "book_list": [],
                    }

                books_by_year[year]["total_books"] += 1
                if book_category.book.id in user_completed_books:
                    books_by_year[year]["read_books"] += 1
                books_by_year[year]["book_list"].append(book_category)

            if books_by_year:
                books_by_category[category] = books_by_year

        context["books_by_category"] = books_by_category
        context["user_completed_books"] = user_completed_books
        return context


def library_list(request):
    user = request.user if request.user.is_authenticated else None

    favorite_library_ids = (
        UserFavoriteLibrary.objects.filter(user=user).values_list(
            "library_id", flat=True
        )
        if user
        else []
    )
    favorite_libraries = Library.objects.filter(id__in=favorite_library_ids)
    non_favorite_libraries = Library.objects.exclude(id__in=favorite_library_ids)

    context = {
        "favorite_libraries": favorite_libraries,
        "non_favorite_libraries": non_favorite_libraries,
    }
    return render(request, "pages/library_list.html", context)


@login_required
def add_favorite_library(request, library_id):
    library = get_object_or_404(Library, id=library_id)
    UserFavoriteLibrary.objects.get_or_create(user=request.user, library=library)
    html = render_to_string(
        "pages/partials/button_library_favorite.html",
        {"library": library, "is_favorite": True, "user": request.user},
        request=request,
    )
    return HttpResponse(html)


@login_required
def remove_favorite_library(request, library_id):
    library = get_object_or_404(Library, id=library_id)
    UserFavoriteLibrary.objects.filter(user=request.user, library=library).delete()
    html = render_to_string(
        "pages/partials/button_library_favorite.html",
        {"library": library, "is_favorite": False, "user": request.user},
        request=request,
    )
    return HttpResponse(html)


@login_required
def toggle_favorite_library(request, library_id):
    if request.method == "POST":
        user = request.user
        library = get_object_or_404(Library, id=library_id)
        favorite, created = UserFavoriteLibrary.objects.get_or_create(
            user=user, library=library
        )

        if not created:
            favorite.delete()

        # Render the button template and pass the library and favorite status
        button_html = render_to_string(
            "pages/partials/button_library_favorite.html",
            {
                "library": library,
                "is_favorite": created,
                "csrf_token": request.COOKIES.get("csrftoken"),
            },
            request=request,
        )
        return HttpResponse(button_html)  # Return the updated button HTML

    return JsonResponse({"error": "Invalid request"}, status=400)


def terms_and_conditions(request):
    return render(request, "pages/terms_and_conditions.html")


def privacy_policy(request):
    return render(request, "pages/privacy_policy.html")


def award_year_list(request):
    # Retrieve distinct category-year combinations
    award_years = (
        BookCategory.objects.values(
            "category", "category__name", "category__slug", "category__id", "year"
        )
        .distinct()
        .order_by(
            "category__name", "-year"
        )  # Sort by category name first, then by year descending
    )

    liked_award_set = set()
    if request.user.is_authenticated:
        liked_awards = AwardYearLike.objects.filter(user=request.user).values_list(
            "category_id", "year"
        )
        liked_award_set = {(like[0], like[1]) for like in liked_awards}

    # Group awards by category name, also store the category slug
    grouped_awards = defaultdict(list)
    category_slugs = {}  # Dictionary to store category slugs

    for award in award_years:
        award["liked"] = (award["category__id"], award["year"]) in liked_award_set
        grouped_awards[award["category__name"]].append(award)
        category_slugs[award["category__name"]] = award[
            "category__slug"
        ]  # Store slug for each category

    context = {
        "grouped_awards": dict(
            grouped_awards
        ),  # Convert defaultdict to a normal dictionary
        "category_slugs": category_slugs,  # Pass slugs to template
    }
    return render(request, "pages/award_year_list.html", context)


@login_required
def add_award_like(request, category_id, year):
    # Change this line to get the Category instead of BookCategory
    category = get_object_or_404(Category, id=category_id)
    # Create the like
    AwardYearLike.objects.get_or_create(user=request.user, category=category, year=year)
    # Render the updated button
    html = render_to_string(
        "pages/partials/award_like_button.html",
        {
            "award": {"category": category.id, "year": year, "liked": True},
            "is_liked": True,
            "user": request.user,
        },
        request=request,
    )
    return HttpResponse(html)


@login_required
def remove_award_like(request, category_id, year):
    category = get_object_or_404(Category, id=category_id)
    # Ensure the record is deleted from the database
    AwardYearLike.objects.filter(
        user=request.user, category=category, year=year
    ).delete()
    # Render the updated button
    html = render_to_string(
        "pages/partials/award_like_button.html",
        {
            "award": {"category": category.id, "year": year, "liked": False},
            "is_liked": False,
            "user": request.user,
        },
        request=request,
    )
    return HttpResponse(html)


@login_required
def toggle_award_year_like(request, category_id, year):
    if request.method == "POST":
        user = request.user
        like, created = AwardYearLike.objects.get_or_create(
            user=user, category_id=category_id, year=year
        )

        if not created:
            # If it wasn't created, it existed, so delete it
            like.delete()
            is_liked = False
        else:
            is_liked = True

        # Render just the button template
        button_html = render_to_string(
            "pages/partials/award_like_button.html",
            {
                "award": {"category": category_id, "year": year},
                "is_liked": is_liked,
                "csrf_token": request.COOKIES.get("csrftoken"),
            },
            request=request,
        )
        return HttpResponse(button_html)

    return JsonResponse({"error": "Invalid request"}, status=400)


@login_required
def my_award_lists(request):
    liked_awards = AwardYearLike.objects.filter(user=request.user)
    liked_award_data = []

    for like in liked_awards:
        books = BookCategory.objects.filter(category=like.category, year=like.year)
        user_books = UserBookCategory.objects.filter(
            user=request.user, book_category__in=books
        )

        completed_books = user_books.filter(completed=True).select_related(
            "book_category__book"
        )
        not_completed_books = books.exclude(
            id__in=completed_books.values_list("book_category", flat=True)
        )

        liked_award_data.append(
            {
                "category": like.category,
                "year": like.year,
                "completed_books": completed_books,
                "not_completed_books": not_completed_books,
            }
        )

    context = {"liked_awards": liked_award_data}
    return render(request, "pages/my_award_lists.html", context)


@login_required
def my_to_read_list(request):
    liked_awards = AwardYearLike.objects.filter(user=request.user)
    print("Liked awards:", liked_awards)
    to_read_books = []

    # Fetch IDs of books marked as completed for the user
    user_completed_books = UserBook.objects.filter(
        user=request.user, completed=True
    ).values_list("book_id", flat=True)

    user = request.user
    favorite_library_ids = UserFavoriteLibrary.objects.filter(user=user).values_list(
        "library_id", flat=True
    )
    favorite_libraries = Library.objects.filter(id__in=favorite_library_ids)
    non_favorite_libraries = Library.objects.exclude(id__in=favorite_library_ids)

    # Debugging
    print("Completed book IDs:", list(user_completed_books))

    for like in liked_awards:
        # Get all BookCategory entries for the liked category and year
        books = BookCategory.objects.filter(category=like.category, year=like.year)

        # Exclude completed books
        unread_books = books.exclude(book_id__in=user_completed_books)
        to_read_books.extend(unread_books)
        to_read_books

    to_read_books = sorted(
        to_read_books,
        key=lambda book: book.book.author.last_name.lower() if book.book.author else "",
    )

    context = {
        "to_read_books": to_read_books,
        "favorite_libraries": favorite_libraries,
        "non_favorite_libraries": non_favorite_libraries,
    }
    return render(request, "pages/my_to_read_list.html", context)


BIBLIOCOMMONS_AVAILABILITY_URL = (
    "https://gateway.bibliocommons.com/v2/libraries/{library_id}/bibs/{book_id}"
    "/availability?locale=en-US"
)
AVAILABILITY_CACHE_SECONDS = 60 * 15
AVAILABILITY_MAX_WORKERS = 10
AVAILABILITY_REQUEST_TIMEOUT = 8  # seconds


def _availability_cache_key(library_id, book_id):
    return f"bibliocommons_avail:{library_id}:{book_id}"


def _fetch_book_availability(session, library_id, book_id):
    """
    Fetch one book's availability from BiblioCommons and reduce it to the
    copies that are on the shelf: a list of
    {"branchName", "collection", "callNumber"} dicts.
    Returns None on failure so failures are not cached.
    """
    url = BIBLIOCOMMONS_AVAILABILITY_URL.format(library_id=library_id, book_id=book_id)
    try:
        response = session.get(url, timeout=AVAILABILITY_REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning("Error fetching data from %s: %s", url, e)
        return None

    available = []
    for item_data in data.get("entities", {}).get("bibItems", {}).values():
        if item_data.get("availability", {}).get("statusType") == "AVAILABLE":
            available.append(
                {
                    "branchName": item_data.get("branchName", "Unknown"),
                    "collection": item_data.get("collection", "Unknown Collection"),
                    "callNumber": item_data.get("callNumber", "Unknown Call Number"),
                }
            )
    return available


AVAILABILITY_BATCH_SIZE = 10


def _parse_book_ids(raw):
    """Split a comma-separated ID string, dropping blanks and duplicates
    (a book can appear on several liked award lists) while keeping order."""
    return list(dict.fromkeys(b.strip() for b in raw.split(",") if b.strip()))


def _get_availability(library_id, book_ids):
    """
    Return {book_id: [on-shelf copies]} for the given books, using cached
    results where available and fetching the rest in parallel. Books whose
    lookup failed are left out of the result.
    """
    cache_keys = {_availability_cache_key(library_id, b): b for b in book_ids}
    cached = cache.get_many(list(cache_keys))
    availability = {cache_keys[k]: v for k, v in cached.items()}
    to_fetch = [b for b in book_ids if b not in availability]

    if to_fetch:
        with requests.Session() as session, ThreadPoolExecutor(
            max_workers=AVAILABILITY_MAX_WORKERS
        ) as pool:
            fetched = dict(
                zip(
                    to_fetch,
                    pool.map(
                        lambda b: _fetch_book_availability(session, library_id, b),
                        to_fetch,
                    ),
                )
            )
        fresh = {b: v for b, v in fetched.items() if v is not None}
        availability.update(fresh)
        cache.set_many(
            {_availability_cache_key(library_id, b): v for b, v in fresh.items()},
            AVAILABILITY_CACHE_SECONDS,
        )
    return availability


@login_required
def get_unique_books_per_branch(request, library_id):
    """
    Render the Power Search page right away. The page's JavaScript then calls
    library_availability_batch a batch at a time, showing progress and
    re-ranking branches as results come in.
    """
    book_ids = _parse_book_ids(request.GET.get("books", ""))

    book_details = {}
    for book in Book.objects.filter(bibliocommons_id__in=book_ids).select_related(
        "author"
    ):
        book_details[book.bibliocommons_id] = {
            "title": book.title,
            "author_first_name": book.author.first_name if book.author else "",
            "author_last_name": book.author.last_name if book.author else "",
            "url": reverse("book_detail", args=[book.slug]) if book.slug else "",
            "image": book.image.url if book.image else "",
        }

    context = {
        "power_search": {
            "bookIds": book_ids,
            "books": book_details,
            "batchUrl": reverse("library_availability_batch", args=[library_id]),
            "batchSize": AVAILABILITY_BATCH_SIZE,
        }
    }
    return render(request, "pages/library_locations.html", context)


@require_http_methods(["GET"])
def library_availability_batch(request, library_id):
    """
    JSON availability for one batch of books:
    {"availability": {book_id: [{branchName, collection, callNumber}, ...]},
     "failed": [book_id, ...]}
    """
    # JSON endpoint: answer 401 instead of redirecting to the login page.
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Login required"}, status=401)
    book_ids = _parse_book_ids(request.GET.get("books", ""))[
        : AVAILABILITY_BATCH_SIZE * 2
    ]
    availability = _get_availability(library_id, book_ids)
    failed = [b for b in book_ids if b not in availability]
    return JsonResponse({"availability": availability, "failed": failed})


@staff_member_required
def incomplete_books_view(request):
    books = Book.objects.filter(
        Q(asin__isnull=True)
        | Q(asin="")
        | Q(bibliocommons_id__isnull=True)
        | Q(bibliocommons_id="")
        | Q(page_count__isnull=True)
    ).order_by("-id")

    return render(request, "pages/incomplete_books.html", {"books": books})


@staff_member_required
def update_book_field(request, pk, field_name):
    if request.method == "POST":
        book = get_object_or_404(Book, pk=pk)
        new_value = request.POST.get("value")
        if hasattr(book, field_name):
            setattr(book, field_name, new_value)
            book.save()
            return JsonResponse({"success": True, "value": new_value})
    return JsonResponse({"success": False}, status=400)


@staff_member_required
def update_book_field(request, pk, field_name):
    book = get_object_or_404(Book, pk=pk)
    if request.method == "GET" and hasattr(book, field_name):
        return render(
            request,
            "pages/partials/edit_field.html",
            {
                "book": book,
                "field_name": field_name,
                "current_value": getattr(book, field_name),
            },
        )
    elif request.method == "POST" and hasattr(book, field_name):
        new_value = request.POST.get("value")
        setattr(book, field_name, new_value)
        book.save()
        return JsonResponse({"success": True, "value": new_value})
    return JsonResponse({"success": False}, status=400)


@user_passes_test(lambda u: u.is_superuser)
def books_without_images(request):
    books = Book.objects.filter(Q(image__isnull=True) | Q(image=""))
    return render(request, "pages/books_without_images.html", {"books": books})


@user_passes_test(lambda u: u.is_superuser)
def upload_book_image(request, pk):
    if request.method == "POST" and request.FILES.get("image"):
        book = get_object_or_404(Book, pk=pk)
        book.image = request.FILES["image"]
        book.save()
        return JsonResponse(
            {
                "message": "Image uploaded successfully",
                "image_url": book.image.url,
            }
        )
    return JsonResponse({"error": "Invalid request"}, status=400)


# Helper function to download and save images
def download_image(url, book):
    response = requests.get(url, stream=True)
    if response.status_code == 200:
        # Generate a unique filename
        ext = os.path.splitext(url.split("?")[0])[1]  # Extract extension from URL
        filename = f"{uuid.uuid4()}{ext}"
        filepath = f"book_images/{filename}"

        # Save the image to the media directory
        full_path = os.path.join("media", filepath)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            for chunk in response.iter_content(1024):
                f.write(chunk)

        # Update the book's image field
        book.image = filepath
        book.save()


# View to scrape and update images
def scrape_book_images(request):
    books = Book.objects.filter(image__exact="", bibliocommons_id__isnull=False)
    print(books)
    results = []

    for book in books:
        url = f"https://hclib.bibliocommons.com/v2/record/{book.bibliocommons_id}"
        print(url)
        response = requests.get(url)
        print(response)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            img_tag = soup.find("div", class_="cp-bib-jacket").find("img")
            print(img_tag)
            if img_tag:
                img_url = img_tag.get("src")
                download_image(img_url, book)
                results.append(
                    {"title": book.title, "image_url": img_url, "status": "Updated"}
                )
            else:
                results.append({"title": book.title, "status": "Image not found"})
        else:
            results.append(
                {
                    "title": book.title,
                    "status": f"Failed to fetch page (Status code: {response.status_code})",
                }
            )

    return JsonResponse({"results": results})


# Template for triggering the scrape process
def scrape_view(request):
    return render(request, "pages/scrape_books.html")


@login_required
def xp_report(request):
    user = request.user
    NEAR_COMPLETION_THRESHOLD = 0.3  # 30%
    # Count the number of completed books
    completed_books_count = UserBook.objects.filter(user=user, completed=True).count()
    # Sum the page counts of completed books
    completed_books_pages = (
        UserBook.objects.filter(user=user, completed=True)
        .select_related("book")
        .aggregate(total_pages=Sum("book__page_count"))["total_pages"]
    ) or 0
    # Get the user's liked award years
    liked_award_years = set(
        AwardYearLike.objects.filter(user=user).values_list("category_id", "year")
    )
    # Initialize lists for different completion states
    completed_lists = []  # New list for completed awards
    near_complete_lists = []
    discoverable_lists = []  # For lists user hasn't liked yet
    # Fetch every (category, year, book) row once and group in Python,
    # instead of querying BookCategory once per category/year.
    books_by_list = defaultdict(list)
    for category_id, year, book_id in BookCategory.objects.values_list(
        "category_id", "year", "book_id"
    ):
        books_by_list[(category_id, year)].append(book_id)
    # Get user's completed books
    user_completed_books = set(
        UserBook.objects.filter(user=user, completed=True).values_list(
            "book_id", flat=True
        )
    )
    # Get category information including slugs
    categories_info = {
        cat["id"]: {"name": cat["name"], "slug": cat["slug"]}
        for cat in Category.objects.values("id", "name", "slug")
    }
    # For each award list
    for (category_id, year), book_ids in books_by_list.items():
        total_books = len(book_ids)
        books_in_list = set(book_ids)
        # Check completion status
        completed_books_in_list = books_in_list & user_completed_books
        completion_ratio = len(completed_books_in_list) / total_books
        # Skip if completion ratio is too low
        if completion_ratio < NEAR_COMPLETION_THRESHOLD:
            continue
        # Prepare list data
        list_data = {
            "category": categories_info[category_id]["name"],
            "category_slug": categories_info[category_id]["slug"],
            "year": year,
            "completed_count": len(completed_books_in_list),
            "total_books": total_books,
            "completion_percentage": round(completion_ratio * 100, 1),
            # Used by the like/unlike button partial (expects category id)
            "award": {"category": category_id, "year": year},
        }
        # Add to appropriate list based on whether it's liked and completion status
        if (category_id, year) in liked_award_years:
            if completion_ratio == 1.0:
                completed_lists.append(list_data)
            else:
                near_complete_lists.append(list_data)
        else:
            discoverable_lists.append(list_data)
    # Sort all lists by completion percentage (highest first)
    completed_lists.sort(
        key=lambda x: x["year"], reverse=True
    )  # Sort completed by year
    near_complete_lists.sort(key=lambda x: x["completion_percentage"], reverse=True)
    discoverable_lists.sort(key=lambda x: x["completion_percentage"], reverse=True)
    # Calculate total points
    points_from_pages = completed_books_pages
    points_from_books = completed_books_count * 100
    points_from_awards = (
        len(completed_lists) * 500
    )  # Updated to use length of completed_lists
    total_points = points_from_pages + points_from_books + points_from_awards
    suggested_books = suggest_books(
        books_by_list,
        user_completed_books,
        liked_award_years,
        categories_info,
        limit=10,
    )
    context = {
        "suggested_books": suggested_books,
        "completed_books_count": completed_books_count,
        "completed_books_pages": completed_books_pages,
        "completed_lists": completed_lists,  # Add completed lists to context
        "near_complete_lists": near_complete_lists,
        "discoverable_lists": discoverable_lists,
        "points_from_pages": points_from_pages,
        "points_from_books": points_from_books,
        "points_from_awards": points_from_awards,
        "total_points": total_points,
    }
    return render(request, "pages/user_report.html", context)


def normalize_text(text):
    """Normalize text by converting to lowercase and removing diacritics."""
    return unidecode(text.strip().lower())


def name_search_q(query, prefix=""):
    """
    Build a Q object matching a person's name against first_name/last_name.

    A single-word query matches either field (existing behavior). A multi-word
    query like "Angela Johnson" also matches when every word appears in either
    the first or last name, so full names, reversed names ("Johnson Angela"),
    and middle names stored in first_name ("Mary Pope Osborne") all match.
    """
    first = f"{prefix}first_name__icontains"
    last = f"{prefix}last_name__icontains"
    query = query.strip()

    q = Q(**{first: query}) | Q(**{last: query})

    terms = query.split()
    if len(terms) > 1:
        all_terms = Q()
        for term in terms:
            all_terms &= Q(**{first: term}) | Q(**{last: term})
        q |= all_terms

    return q


def search_view(request):
    query = request.GET.get("q", "")

    if not query:
        return render(
            request,
            "pages/search/search_results.html",
            {
                "query": query,
                "authors": [],
                "books": [],
                "illustrators": [],
            },
        )

    authors = Author.objects.filter(name_search_q(query)).distinct()

    illustrators = Illustrator.objects.filter(name_search_q(query)).distinct()

    books = Book.objects.filter(
        Q(title__icontains=query)
        | name_search_q(query, prefix="author__")
        | name_search_q(query, prefix="illustrator__")
        | Q(isbn__icontains=query)
    ).distinct()

    # Paginate books
    page_number = int(request.GET.get("page", 1))
    books_paginator = Paginator(books, 10)
    books_page = books_paginator.get_page(page_number)

    if request.headers.get("HX-Request"):
        return render(
            request,
            "pages/search/partials/book_results.html",
            {
                "books": books_page,
                "query": query,
            },
        )

    return render(
        request,
        "pages/search/search_results.html",
        {
            "query": query,
            "authors": authors,
            "illustrators": illustrators,
            "books": books_page,
            "total_books": books.count(),
        },
    )


def search_autocomplete(request):
    query = request.GET.get("q", "")
    if len(query) < 2:
        return render(
            request, "pages/search/partials/autocomplete_results.html", {"results": []}
        )

    authors = Author.objects.filter(name_search_q(query))[:5]

    illustrators = Illustrator.objects.filter(name_search_q(query))[:5]

    books = Book.objects.filter(Q(title__icontains=query))[:5]

    results = {
        "authors": authors,
        "illustrators": illustrators,
        "books": books,
        "query": query,
    }

    return render(request, "pages/search/partials/autocomplete_results.html", results)


def author_detail(request, author_slug):
    author = get_object_or_404(Author, slug=author_slug)

    # Get all books by this author
    books = author.books.all().order_by("title")

    # Paginate the books
    paginator = Paginator(books, 12)  # Show 12 books per page
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)
    page_obj.object_list = _annotate_completed(request.user, page_obj.object_list)

    if request.headers.get("HX-Request"):
        return render(
            request,
            "pages/authors/partials/book_list.html",
            {"books": page_obj, "author": author},
        )

    return render(
        request,
        "pages/authors/author_detail.html",
        {
            "author": author,
            "books": page_obj,
            "total_books": books.count(),
            **person_seo(author.full_name, list(books[:6]), books.count()),
        },
    )


def illustrator_detail(request, illustrator_id):
    illustrator = get_object_or_404(Illustrator, id=illustrator_id)

    # Get all books by this author
    books = illustrator.books.all().order_by("title")

    # Paginate the books
    paginator = Paginator(books, 12)  # Show 12 books per page
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)
    page_obj.object_list = _annotate_completed(request.user, page_obj.object_list)

    if request.headers.get("HX-Request"):
        return render(
            request,
            "pages/authors/partials/book_list.html",
            {"books": page_obj, "illustrator": illustrator},
        )

    return render(
        request,
        "pages/authors/author_detail.html",
        {
            "illustrator": illustrator,
            "books": page_obj,
            "total_books": books.count(),
            **person_seo(
                illustrator.full_name, list(books[:6]), books.count(), illustrated=True
            ),
        },
    )


AMAZON_LOOKUP_RESULTS_SHOWN = 2
PRINT_BOOK_FORMATS = ("paperback", "hardcover")


def _normalize_match_text(value):
    """Lowercase, strip accents and punctuation, and collapse whitespace."""
    value = unidecode.unidecode(str(value or "")).lower()
    value = value.replace("&", " and ")
    value = re.sub(r"[^\w\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _title_variants(title):
    """
    The Amazon title as-is, plus the title with trailing (...) / [...] groups
    removed, since Amazon routinely appends series or edition notes such as
    "(Newbery Medal Book)" or "[Paperback]".
    """
    variants = {_normalize_match_text(title)}
    stripped = str(title or "")
    while True:
        shorter = re.sub(r"\s*[\(\[][^\(\)\[\]]*[\)\]]\s*$", "", stripped)
        if shorter == stripped:
            break
        stripped = shorter
        variants.add(_normalize_match_text(stripped))
    return variants


def _result_author_names(item):
    """Collect author names from an ASIN Data API search result."""
    names = []
    authors = item.get("authors") or []
    if isinstance(authors, list):
        for a in authors:
            if isinstance(a, dict):
                names.append(a.get("name", ""))
            else:
                names.append(str(a))
    for key in ("author", "brand"):
        val = item.get(key)
        if isinstance(val, dict):
            names.append(val.get("name", ""))
        elif val:
            names.append(str(val))
    return [n for n in (_normalize_match_text(n) for n in names) if n]


def _result_format(item):
    """
    Return the lowercase format name ("paperback", "hardcover", "kindle", ...)
    of the specific ASIN in this search result, or "" if it can't be determined.
    """
    for key in ("book_format", "format", "binding"):
        if item.get(key):
            return str(item[key]).lower()
    price = item.get("price") or {}
    if isinstance(price, dict) and price.get("name"):
        return str(price["name"]).lower()
    prices = item.get("prices") or []
    if prices and isinstance(prices[0], dict) and prices[0].get("name"):
        return str(prices[0]["name"]).lower()
    return ""


def _is_exact_amazon_match(item, book):
    """Same title, same author, and a paperback or hardcover edition."""
    target_title = _normalize_match_text(book.title)
    if not target_title or target_title not in _title_variants(item.get("title")):
        return False

    target_author = _normalize_match_text(book.author)
    if not target_author or target_author not in _result_author_names(item):
        return False

    fmt = _result_format(item)
    return any(f in fmt for f in PRINT_BOOK_FORMATS)


def _apply_amazon_result(book, asin, image_url):
    """Save ASIN, cover image and page count onto a book from an Amazon result."""
    if asin and not book.asin:
        book.asin = asin

    if image_url and not book.image:
        response = requests.get(image_url)
        if response.status_code == 200:
            from django.core.files.base import ContentFile

            image_name = f"{book.pk}_cover.jpg"
            book.image.save(image_name, ContentFile(response.content), save=True)

    if not book.page_count and asin:
        result = extract_page_count(lookup_page_count_on_amazon(asin), asin)
        if result:
            _, page_count_value = result
            book.page_count = page_count_value

    book.save()


def lookup_book(request, pk):
    book = get_object_or_404(Book, pk=pk)

    # Get search parameters from the book
    title = book.title
    author = book.author

    # https://app.asindataapi.com/account
    params = {
        "api_key": settings.ASINDATAAPI,
        "type": "search",
        "amazon_domain": "amazon.com",
        "search_term": f"{title} {author}",
        "exclude_sponsored": "true",
        "max_page": "1",
        "output": "json",
        "include_html": "false",
        "category_id": "283155",
        "page": "1",
    }

    try:
        api_result = requests.get("https://api.asindataapi.com/request", params)
        data = api_result.json()
        search_results = data.get("search_results", [])

        # If any result is an exact match (same title + author, paperback or
        # hardcover), accept it automatically and return the updated row.
        exact = next(
            (item for item in search_results if _is_exact_amazon_match(item, book)),
            None,
        )
        if exact:
            _apply_amazon_result(book, exact.get("asin"), exact.get("image"))
            response = render(
                request,
                "pages/partials/book_row.html",
                {"book": book, "auto_matched": True},
            )
            # The button targets the results <div>; swap the whole row instead.
            response["HX-Retarget"] = f"#book-row-{book.pk}"
            response["HX-Reswap"] = "outerHTML"
            return response

        results = [
            {"title": item["title"], "asin": item["asin"], "image": item["image"]}
            for item in search_results[:AMAZON_LOOKUP_RESULTS_SHOWN]
        ]

        # Return the rendered HTML directly instead of wrapping in JSON
        return render(
            request,
            "pages/partials/book_results.html",
            {"results": results, "book_id": pk},
        )
    except Exception as e:
        return HttpResponse(f"Error: {str(e)}", status=400)


def extract_page_count(amazon_product_json, asin):
    """
    Extract the page count from specifications_flat in the JSON data.

    Args:
        json_data (str or dict): JSON data as a string or dictionary

    Returns:
        int: The page count extracted from the specifications_flat field
    """
    # Convert to dictionary if input is a string
    if isinstance(amazon_product_json, str):
        try:
            data = json.loads(amazon_product_json)
        except json.JSONDecodeError:
            return None
    else:
        data = amazon_product_json

    # Access the specifications_flat field
    specs_flat = data.get("product", {}).get("specifications_flat", "")

    # Use regex to find the page count
    match = re.search(r"(\d+)\s+pages", specs_flat)

    if match:
        print(asin, int(match.group(1)))
        return (asin, int(match.group(1)))

    # Fallback: look in the specifications list
    specifications = data.get("product", {}).get("specifications", [])
    for spec in specifications:
        if "Hardcover" in spec.get("name", "") or "Paperback" in spec.get("name", ""):
            match = re.search(r"(\d+)\s+pages", spec.get("value", ""))
            if match:
                print(asin, int(match.group(1)))
                return (asin, int(match.group(1)))

    return None


def lookup_page_count_on_amazon(asin):
    # this

    params = {
        "api_key": "E945927E67D4422398408C6CCB64513F",
        "amazon_domain": "amazon.com",
        "asin": asin,
        "type": "product",
    }

    # make the http GET request to ASIN Data API
    api_result = requests.get("https://api.asindataapi.com/request", params)

    # print the JSON response from ASIN Data API

    return json.dumps(api_result.json())


# for asin in asins:
#    extract_page_count(lookup_page_count_on_amazon(asin),asin)

# page_count = extract_page_count(lookup_page_count_on_amazon('133823613X'),"133823613X")


def update_book_from_api(request, pk):
    if request.method == "POST":
        book = get_object_or_404(Book, pk=pk)
        asin = request.POST.get("asin")
        image_url = request.POST.get("image")

        try:
            _apply_amazon_result(book, asin, image_url)

            # Return the updated row HTML
            return render(request, "pages/partials/book_row.html", {"book": book})

        except Exception as e:
            return HttpResponse(f"Error: {str(e)}", status=400)

    return HttpResponse("Invalid request", status=400)


class AuthorListView(LoginRequiredMixin, View):
    def get(self, request):
        # Find first names that appear more than once
        duplicate_first_names = (
            Author.objects.values("first_name")
            .annotate(count=Count("first_name"))
            .filter(count__gt=1)
            .values_list("first_name", flat=True)
        )
        # Find last names that appear more than once
        duplicate_last_names = (
            Author.objects.values("last_name")
            .annotate(count=Count("last_name"))
            .filter(count__gt=1)
            .values_list("last_name", flat=True)
        )
        # Filter authors to only include those with duplicate first OR last names
        authors = Author.objects.filter(
            Q(first_name__in=duplicate_first_names)
            | Q(last_name__in=duplicate_last_names)
        ).order_by("last_name", "first_name")

        # Convert to list and add highlighting flag for consecutive same first names
        authors_list = list(authors)
        for i, author in enumerate(authors_list):
            if i > 0 and author.first_name == authors_list[i - 1].first_name:
                author.highlight_consecutive = True
            else:
                author.highlight_consecutive = False

        return render(
            request, "pages/authors/author_list.html", {"authors": authors_list}
        )


class AuthorConsolidateView(View):
    @transaction.atomic
    def post(self, request):
        primary_author_id = request.POST.get("primary_author")
        secondary_author_id = request.POST.get("secondary_author")

        # Validate inputs
        if not primary_author_id or not secondary_author_id:
            messages.error(
                request, "Both primary and secondary authors must be selected."
            )
            return redirect("author_list")

        if primary_author_id == secondary_author_id:
            messages.error(request, "Primary and secondary authors must be different.")
            return redirect("author_list")

        # Get author objects
        try:
            primary_author = Author.objects.get(pk=primary_author_id)
            secondary_author = Author.objects.get(pk=secondary_author_id)
        except Author.DoesNotExist:
            messages.error(request, "One or both of the selected authors do not exist.")
            return redirect("author_list")

        # Get all books by the secondary author
        secondary_books = Book.objects.filter(author=secondary_author)

        # Update all books to use the primary author
        for book in secondary_books:
            book.author = primary_author
            book.save()

        # Delete the secondary author
        secondary_author.delete()

        messages.success(
            request,
            f"Successfully consolidated {secondary_author} into {primary_author}. "
            f"{secondary_books.count()} books were updated.",
        )

        return redirect("author_list")


def upload_book_categories(request):
    if request.method == "POST" and request.FILES.get("csv_file"):
        csv_file = request.FILES["csv_file"]
        try:
            # First, validate the file and get row count
            validation_result = validate_upload_file(csv_file)
            if not validation_result["is_valid"]:
                for error in validation_result["errors"]:
                    messages.error(request, error)
                return render(request, "pages/upload_book_categories.html")

            total_rows = validation_result["total_rows"]
            messages.info(
                request,
                f"File validated successfully. Processing {total_rows} records...",
            )

            # Reset file pointer after validation
            csv_file.seek(0)

            # Process in batches to avoid timeout
            batch_size = 100  # Adjust based on your server capacity
            processed_count = 0
            error_count = 0

            # Pre-load existing data to reduce database queries
            existing_books_cache = cache_existing_books()
            existing_authors_cache = cache_existing_authors()
            existing_illustrators_cache = cache_existing_illustrators()
            categories_cache = {cat.id: cat for cat in Category.objects.all()}
            award_levels_cache = {level.id: level for level in AwardLevel.objects.all()}

            # Decode file once
            decoded_file = csv_file.read().decode("utf-8-sig").splitlines()
            reader = csv.DictReader(decoded_file, delimiter="\t")

            # Process in batches
            batch = []
            for row_num, row in enumerate(reader, 1):
                batch.append((row_num, row))

                if len(batch) >= batch_size:
                    success, errors = process_batch(
                        batch,
                        existing_books_cache,
                        existing_authors_cache,
                        existing_illustrators_cache,
                        categories_cache,
                        award_levels_cache,
                    )
                    processed_count += success
                    error_count += errors
                    batch = []

                    # Optional: Add progress message for very large uploads
                    if row_num % 500 == 0:
                        messages.info(
                            request, f"Processed {row_num} of {total_rows} records..."
                        )

            # Process remaining batch
            if batch:
                success, errors = process_batch(
                    batch,
                    existing_books_cache,
                    existing_authors_cache,
                    existing_illustrators_cache,
                    categories_cache,
                    award_levels_cache,
                )
                processed_count += success
                error_count += errors

            # Clear caches after processing
            cache.delete_many(
                ["existing_books", "existing_authors", "existing_illustrators"]
            )

            if error_count > 0:
                messages.warning(
                    request,
                    f"Upload completed with {error_count} errors. {processed_count} records processed successfully.",
                )
            else:
                messages.success(
                    request,
                    f"Book categories uploaded successfully! {processed_count} records processed.",
                )

            return redirect("upload_book_categories")

        except Exception as e:
            messages.error(request, f"Error processing file: {str(e)}")

    return render(request, "pages/upload_book_categories.html")


"""Update books using amazon api"""


def amazon_api_incomplete_books_view(request):
    """Enhanced view to show books with missing data and enrichment options"""
    books = get_books_needing_enrichment()

    # Add pagination if needed
    paginator = Paginator(books, 100)  # Show 25 books per page
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    context = {
        "books": page_obj,
        "total_count": books.count(),
    }

    return render(request, "pages/incomplete_books_amazon_bulk.html", context)


def enrich_book_view(request, pk):
    """View to enrich a single book via AJAX"""
    if request.method == "POST":
        success, message = enrich_single_book(pk)

        if success:
            book = Book.objects.get(pk=pk)
            return render(request, "pages/partials/book_row.html", {"book": book})
        else:
            return HttpResponse(f"Error: {message}", status=400)

    return HttpResponse("Invalid request", status=400)


def get_books_needing_enrichment():
    """Get queryset of books that need data enrichment"""
    return (
        Book.objects.filter(
            Q(asin__isnull=True)
            | Q(asin="")
            | Q(page_count__isnull=True)
            | Q(image__isnull=True)
            | Q(image="")
        )
        .select_related("author")
        .order_by("-id")
    )


def bulk_enrich_books_view(request):
    """View to start bulk enrichment process"""
    if request.method == "POST":
        limit = int(request.POST.get("limit", 10))

        try:
            api_key = getattr(settings, "ASINDATAAPI", None)
            amazon_matcher = AmazonBookMatcher(api_key)
            enricher = BookDataEnricher(amazon_matcher)

            books = get_books_needing_enrichment()[:limit]
            processed = 0
            updated = 0

            for book in books:
                try:
                    if enricher.enrich_book(book):
                        updated += 1
                    processed += 1
                    time.sleep(1)  # Rate limiting
                except Exception as e:
                    print(f"Error processing {book.title}: {e}")
                    processed += 1

            return JsonResponse(
                {
                    "success": True,
                    "processed": processed,
                    "updated": updated,
                    "message": f"Processed {processed} books, updated {updated}",
                }
            )

        except Exception as e:
            return JsonResponse({"success": False, "error": str(e)})

    return JsonResponse({"success": False, "error": "Invalid request"})


def enrich_single_book(book_id):
    """Utility function to enrich a single book by ID"""
    try:
        book = Book.objects.get(id=book_id)
        api_key = getattr(settings, "ASINDATAAPI", None)

        if not api_key:
            return False, "API key not configured"

        amazon_matcher = AmazonBookMatcher(api_key)
        enricher = BookDataEnricher(amazon_matcher)

        success = enricher.enrich_book(book)
        return success, "Book enriched successfully" if success else "No updates made"

    except Book.DoesNotExist:
        return False, "Book not found"
    except Exception as e:
        return False, str(e)


# bibliocommons update functions:
def no_bibliocommons(request):
    """Display books with missing bibliocommons_id fields"""

    books = (
        Book.objects.filter(
            models.Q(bibliocommons_id__isnull=True)
            | models.Q(bibliocommons_id__exact="")
        )
        .select_related("author")
        .order_by("-id")
    )

    context = {
        "books": books,
    }
    return render(request, "pages/no_bibliocommons.html", context)


@csrf_exempt
@require_http_methods(["POST"])
def enhance_book(request, book_id):
    """Enhance a book with bibliocommons data from RSS feed"""
    try:
        book = get_object_or_404(Book, id=book_id)

        # Construct the search query: "title lastname, firstname"
        # query = f"{book.title} {book.author.last_name}, {book.author.first_name}"
        query = f"{book.title} {book.author.last_name}"
        encoded_query = urllib.parse.quote(query)

        # RSS URL (includes library code. Update this to dynamic field.)
        rss_url = f"https://gateway.bibliocommons.com/v2/libraries/bpl/rss/search?query={encoded_query}&searchType=smart&f_PRIMARY_LANGUAGE=eng&view=groupe"

        # Fetch and parse RSS
        try:
            with urllib.request.urlopen(rss_url) as response:
                rss_data = response.read()
        except urllib.error.URLError as e:
            return JsonResponse(
                {"success": False, "message": f"Error fetching RSS: {str(e)}"}
            )

        # Parse XML
        try:
            root = ET.fromstring(rss_data)
        except ET.ParseError as e:
            return JsonResponse(
                {"success": False, "message": f"Error parsing RSS XML: {str(e)}"}
            )

        # Find matching item
        bibliocommons_id = None
        found_match = False

        for item in root.findall(".//item"):
            # Get title
            title_elem = item.find("title")
            if title_elem is None:
                continue
            item_title = title_elem.text.strip() if title_elem.text else ""

            # Get creator (author)
            creator_elem = item.find(".//{http://purl.org/dc/elements/1.1/}creator")
            if creator_elem is None:
                continue
            item_creator = creator_elem.text.strip() if creator_elem.text else ""
            print(item_creator)
            # Get format
            format_elem = item.find("format")
            if format_elem is None:
                continue
            item_format = format_elem.text.strip() if format_elem.text else ""

            # Get link
            link_elem = item.find("link")
            if link_elem is None:
                continue
            item_link = link_elem.text.strip() if link_elem.text else ""

            # Check for matches
            title_match = book.title.lower().strip() in item_title.lower().strip()
            print(f"title match: {title_match}")
            # expected_author = f"{book.author.last_name}, {book.author.first_name}"
            expected_author = f"{book.author.last_name}"
            print(expected_author)
            # author_match = expected_author.lower().strip() == item_creator.lower().strip()
            author_match = (
                expected_author.lower().strip()
                == item_creator.split(",")[0].lower().strip()
            )
            print(f"author match: {author_match}")
            format_match = item_format in ["BK", "LPRINT"]
            print(f"format match: {format_match}")

            if title_match and author_match and format_match:
                print("all fields matched")
                # Extract bibliocommons ID from link
                # Link format: https://hclib.bibliocommons.com/item/show/6496020109
                if "/item/show/" in item_link:
                    # isolate number from RSS
                    bibliocommons_id = item_link.split("/")[-1]
                    # convert to final format ("S" + library id + "C" + BookID)
                    bibliocommons_id = (
                        "S" + bibliocommons_id[7:] + "C" + bibliocommons_id[:7]
                    )

                    found_match = True
                    print(f"found match: {found_match}")
                    print(f"Bibliocommons ID: {bibliocommons_id}")
                    break

        if found_match and bibliocommons_id:
            # Update the book record
            book.bibliocommons_id = bibliocommons_id
            book.save()

            return JsonResponse(
                {
                    "success": True,
                    "message": f"Book enhanced with bibliocommons ID: {bibliocommons_id}",
                    "bibliocommons_id": bibliocommons_id,
                }
            )
        else:
            return JsonResponse(
                {"success": False, "message": "No matching record found"}
            )

    except Exception as e:
        return JsonResponse(
            {"success": False, "message": f"Unexpected error: {str(e)}"}
        )


def update_bibliocommons_id(request, book_id):
    """Manual update of bibliocommons_id via form submission"""
    if request.method == "POST":
        book = get_object_or_404(Book, id=book_id)
        bibliocommons_id = request.POST.get("bibliocommons_id", "").strip()

        if bibliocommons_id:
            book.bibliocommons_id = bibliocommons_id
            book.save()
            messages.success(request, f'Bibliocommons ID updated for "{book.title}"')
        else:
            messages.error(request, "Please provide a valid bibliocommons ID")

    return redirect("no_bibliocommons")
