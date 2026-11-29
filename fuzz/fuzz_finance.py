"""Hypothesis fuzz tests. Not part of the regular suite.
pip install -r fuzz/requirements.txt
python manage.py test fuzz.fuzz_finance -v 2
"""
import csv
import io
import os
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path
from django.contrib.auth.models import User
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from hypothesis import HealthCheck, given, settings, strategies as st
from hypothesis.extra.django import TestCase
from finance.models import MAX_CENTS, BudgetLimit, Category, Transaction
from finance.templatetags.money import money
from finance.views import csv_safe
from scripts.database import backup, validate

settings.register_profile("fuzz", max_examples=int(os.environ.get("FUZZ_EXAMPLES", "300")), deadline=None,
                          suppress_health_check=[HealthCheck.too_slow])
settings.load_profile("fuzz")
STATIC = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
          "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}

junk = st.text(max_size=40)
amounts = st.one_of(st.decimals(min_value="0.01", max_value="9999999999.99", places=2).map(str),
                    st.integers().map(str), st.floats().map(str), junk)
# Plain st.dates() rarely reaches the edges of the range, so the first and last years are drawn separately.
any_date = st.one_of(st.dates(), st.dates(max_value=date(1, 12, 31)), st.dates(min_value=date(9999, 1, 1)))
dates = st.one_of(any_date.map(date.isoformat), junk)
months = st.one_of(any_date.map(lambda d: f"{d.year:04d}-{d.month:02d}"), junk)
categories = st.one_of(st.sampled_from(["food", "salary", "foreign"]), junk)
comments = st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), max_size=300)

@override_settings(STORAGES=STATIC)
class WebFuzz(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", password="Test-password-12345")
        cls.bob = User.objects.create_user("bob", password="Other-password-12345")
        cls.food = Category.objects.create(owner=cls.alice, name="Продукты", kind="expense")
        cls.salary = Category.objects.create(owner=cls.alice, name="Зарплата", kind="income")
        cls.foreign = Category.objects.create(owner=cls.bob, name="Чужая", kind="expense")
        Transaction.objects.create(owner=cls.alice, category=cls.food, kind="expense", amount_cents=50000, date=date(2026, 10, 1))
        # Random marker: Hypothesis also feeds string literals from this file into the inputs.
        cls.secret = "bob-" + uuid.uuid4().hex
        Transaction.objects.create(owner=cls.bob, category=cls.foreign, kind="expense", amount_cents=100,
                                   date=date(2026, 10, 1), comment=cls.secret)

    def setup_example(self):
        super().setup_example()
        self.client.force_login(self.alice)

    def pk(self, value):
        return getattr(self, value).pk if value in ("food", "salary", "foreign") else value

    def check_pages(self, *names):
        for name in names:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, self.secret)

    @given(kind=st.one_of(st.sampled_from(["income", "expense"]), junk), amount=amounts, day=dates,
           category=categories, comment=st.text(max_size=400))
    def test_transaction_form(self, kind, amount, day, category, comment):
        response = self.client.post(reverse("transaction_create"), {"kind": kind, "amount": amount, "date": day,
                                                                   "category": self.pk(category), "comment": comment})
        self.assertIn(response.status_code, (200, 302))
        for item in Transaction.objects.select_related("category"):
            self.assertTrue(0 < item.amount_cents <= MAX_CENTS)
            self.assertEqual(item.category.owner_id, item.owner_id)
            self.assertEqual(item.category.kind, item.kind)
        self.check_pages("dashboard", "transactions", "report")

    @given(st.decimals(min_value="0.01", max_value="9999999999.99", places=2))
    def test_amount_is_exact(self, value):
        self.client.post(reverse("transaction_create"), {"kind": "income", "amount": str(value),
                                                        "date": "2026-10-05", "category": self.salary.pk})
        self.assertEqual(Transaction.objects.get(category=self.salary).amount_cents, int(value * 100))

    @given(category=categories, month=months, amount=amounts)
    def test_limit_form(self, category, month, amount):
        response = self.client.post(reverse("limit_create"), {"category": self.pk(category), "month": month, "amount": amount})
        self.assertIn(response.status_code, (200, 302))
        self.assertFalse(BudgetLimit.objects.filter(owner=self.alice).exclude(category__owner=self.alice).exists())
        self.check_pages("limits", "dashboard")

    @given(name=st.text(max_size=80), kind=st.one_of(st.sampled_from(["income", "expense"]), junk))
    def test_category_form(self, name, kind):
        response = self.client.post(reverse("category_create"), {"name": name, "kind": kind})
        self.assertIn(response.status_code, (200, 302))
        response = self.client.post(reverse("category_edit", args=[self.food.pk]), {"name": name, "kind": kind})
        self.assertIn(response.status_code, (200, 302))
        # The category is used by an operation, so its kind must stay the same.
        self.assertEqual(Category.objects.get(pk=self.food.pk).kind, "expense")
        self.check_pages("categories", "transactions")

    @given(st.dictionaries(st.sampled_from(["start", "end", "kind", "category", "page"]),
                           st.one_of(dates, categories, st.sampled_from(["income", "expense"]))))
    def test_filters(self, params):
        params = {key: self.pk(value) for key, value in params.items()}
        for name in ["transactions", "report"]:
            response = self.client.get(reverse(name), params)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, self.secret)
        response = self.client.get(reverse("export_csv"), params)
        self.assertIn(response.status_code, (200, 400))
        self.assertNotIn(self.secret, response.content.decode("utf-8-sig"))

    @given(name=st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"), min_size=1, max_size=60),
           texts=st.lists(comments, min_size=1, max_size=5))
    def test_csv_export(self, name, texts):
        category, _ = Category.objects.get_or_create(owner=self.alice, name=name.strip() or "x", kind="expense")
        for text in texts:
            Transaction.objects.create(owner=self.alice, category=category, kind="expense", amount_cents=100,
                                       date=date(2026, 10, 5), comment=text)
        response = self.client.get(reverse("export_csv"), {"category": category.pk})
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"), newline=""), delimiter=";"))
        saved = Transaction.objects.filter(category=category).values_list("comment", flat=True)
        self.assertEqual(sorted(row[4] for row in rows[1:]), sorted(csv_safe(text) for text in saved))
        for row in rows[1:]:
            self.assertEqual(row[2], csv_safe(category.name))
            for cell in (row[2], row[4]):
                self.assertFalse(cell.lstrip().startswith(("=", "+", "-", "@")) or cell.startswith(("\t", "\r", "\n")))

class RegisterFuzz(TestCase):
    @given(username=st.text(max_size=160), password=st.text(max_size=80))
    def test_register(self, username, password):
        response = self.client.post(reverse("register"), {"username": username, "password1": password, "password2": password})
        self.assertIn(response.status_code, (200, 302))

class UtilsFuzz(TestCase):
    @given(st.integers(min_value=-10**18, max_value=10**18))
    def test_money_roundtrip(self, cents):
        text = money(cents)
        self.assertEqual(int(text.replace("−", "-").replace(" ", "").replace("₽", "").replace(",", "")), cents)

class BackupFuzz(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        user = User.objects.create_user("carol", password="Test-password-12345")
        food = Category.objects.create(owner=user, name="Продукты", kind="expense")
        Transaction.objects.create(owner=user, category=food, kind="expense", amount_cents=150000, date=date(2026, 10, 5))
        with closing(sqlite3.connect(root / "source.sqlite3")) as target, target:
            target.executescript("\n".join(connection.connection.iterdump()))
        backup(root / "source.sqlite3", root / "backup.sqlite3")
        cls.original = (root / "backup.sqlite3").read_bytes()
        cls.path = root / "fuzzed.sqlite3"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        super().tearDownClass()

    def check(self, data):
        self.path.write_bytes(data)
        try:
            validate(self.path)
        except (ValueError, sqlite3.Error):
            pass

    @given(st.binary(max_size=4096))
    def test_random_file(self, data):
        self.check(data)

    @given(st.lists(st.tuples(st.integers(min_value=0), st.integers(min_value=0, max_value=255)), min_size=1, max_size=30))
    def test_mutated_backup(self, flips):
        data = bytearray(self.original)
        for position, value in flips:
            data[position % len(data)] = value
        self.check(bytes(data))
