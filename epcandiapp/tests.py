import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import FieldDoesNotExist
from django.test import TestCase

from epcandiapp.models import AnalyticsEvent, ContactForm, News, SubscribeForm


class AdminLoginRateLimitTests(TestCase):
	def setUp(self):
		cache.clear()
		get_user_model().objects.create_superuser(
			username="admin",
			email="admin@example.com",
			password="StrongPass123!",
		)

	def test_admin_login_locked_after_failed_attempts(self):
		for _ in range(3):
			response = self.client.post(
				"/admin/login/",
				{"username": "admin", "password": "wrong-password"},
				REMOTE_ADDR="127.0.0.1",
				secure=True,
			)
			self.assertIn(response.status_code, [200, 302])

		blocked = self.client.post(
			"/admin/login/",
			{"username": "admin", "password": "StrongPass123!"},
			REMOTE_ADDR="127.0.0.1",
			secure=True,
		)
		self.assertEqual(blocked.status_code, 429)
		self.assertIn("Too many failed admin login attempts", blocked.content.decode("utf-8"))


class AnalyticsSecurityTests(TestCase):
	def setUp(self):
		cache.clear()

	def _post_event(self, payload):
		return self.client.post(
			"/api/track/",
			data=json.dumps(payload),
			content_type="application/json",
			REMOTE_ADDR="127.0.0.1",
			secure=True,
		)

	def test_track_event_accepts_sql_injection_style_strings_safely(self):
		payload = {
			"user_id": "u_test_sql",
			"session_id": "s_test_sql",
			"event_type": "custom_event",
			"event_name": "search_query",
			"metadata": {
				"query": "' OR '1'='1; DROP TABLE users; --",
				"path": "/news/?q=' OR '1'='1",
			},
		}

		response = self._post_event(payload)
		self.assertEqual(response.status_code, 200)
		event = AnalyticsEvent.objects.latest("id")
		self.assertIn("DROP TABLE", event.metadata_json)

	def test_track_event_redacts_sensitive_and_keeps_xss_as_text(self):
		payload = {
			"user_id": "u_test_xss",
			"session_id": "s_test_xss",
			"event_type": "form_submit",
			"event_name": "contact_submit",
			"metadata": {
				"message": "<script>alert('xss')</script>",
				"password": "SuperSecret!",
				"email": "user@example.com",
			},
		}

		response = self._post_event(payload)
		self.assertEqual(response.status_code, 200)
		event = AnalyticsEvent.objects.latest("id")
		self.assertIn("<script>alert('xss')</script>", event.metadata_json)
		self.assertIn("\"password\":\"[redacted]\"", event.metadata_json)
		self.assertIn("\"email\":\"[redacted]\"", event.metadata_json)

	def test_track_event_rejects_unsupported_event_type(self):
		payload = {
			"user_id": "u_bad_event",
			"session_id": "s_bad_event",
			"event_type": "sql_injection",
		}
		response = self._post_event(payload)
		self.assertEqual(response.status_code, 400)

	def test_track_event_handles_negative_performance_metrics_gracefully(self):
		payload = {
			"user_id": "u_test_neg",
			"session_id": "s_test_neg",
			"event_type": "performance",
			"ttfb_ms": -1306,
			"duration_ms": 0,
		}
		response = self._post_event(payload)
		self.assertEqual(response.status_code, 200)
		event = AnalyticsEvent.objects.latest("id")
		self.assertIsNone(event.ttfb_ms)
		self.assertEqual(event.duration_ms, 0)


class FormHoneypotTests(TestCase):
	def setUp(self):
		cache.clear()

	def test_contact_form_honeypot_discards_bot_and_shows_success(self):
		payload = {
			"query_type": "Sales",
			"name": "Spam Bot",
			"email": "spambot@example.com",
			"organisation": "Spam Corp",
			"subject": "Buy cheap watches",
			"message": "Click this link now!",
			"company_fax": "123-456-7890",
		}
		response = self.client.post("/contact/", data=payload, secure=True)
		self.assertEqual(response.status_code, 200)
		self.assertIn("Thank you! Your message has been received.", response.content.decode("utf-8"))
		self.assertEqual(ContactForm.objects.filter(email="spambot@example.com").count(), 0)

	def test_contact_form_legacy_honeypot_also_discards_bot(self):
		payload = {
			"query_type": "Sales",
			"name": "Spam Bot 2",
			"email": "spambot2@example.com",
			"organisation": "Spam Corp",
			"subject": "Buy cheap watches",
			"message": "Click this link now!",
			"website_url": "http://spam-link.com",
		}
		response = self.client.post("/contact/", data=payload, secure=True)
		self.assertEqual(response.status_code, 200)
		self.assertIn("Thank you! Your message has been received.", response.content.decode("utf-8"))
		self.assertEqual(ContactForm.objects.filter(email="spambot2@example.com").count(), 0)

	def test_contact_form_legitimate_submission_saves_to_db(self):
		payload = {
			"query_type": "Feedback / Suggestions",
			"name": "John Doe",
			"email": "johndoe@example.com",
			"organisation": "Real Co",
			"subject": "Great magazine",
			"message": "I love the articles.",
			"company_fax": "",
		}
		response = self.client.post("/contact/", data=payload, secure=True)
		self.assertEqual(response.status_code, 200)
		self.assertIn("Thank you! Your message has been received.", response.content.decode("utf-8"))
		self.assertEqual(ContactForm.objects.filter(email="johndoe@example.com").count(), 1)

	def test_subscribe_form_honeypot_discards_bot_and_shows_success(self):
		payload = {
			"first_name": "Spam",
			"last_name": "Bot",
			"email": "spambot_sub@example.com",
			"mobile": "1234567890",
			"address": "123 Fake St",
			"city": "Mumbai",
			"state": "Maharashtra",
			"pincode": "400001",
			"subscription_type": "print_1y",
			"company_fax": "BotFaxNumber",
		}
		response = self.client.post("/subscribe/", data=payload, secure=True)
		self.assertEqual(response.status_code, 200)
		self.assertIn("Thank you! Your registration has been submitted.", response.content.decode("utf-8"))
		self.assertEqual(SubscribeForm.objects.filter(email="spambot_sub@example.com").count(), 0)


class NewsWithoutDatesTests(TestCase):
	def setUp(self):
		self.top_news = News.objects.create(
			heading="Top Infrastructure Update",
			top_news=True,
			news="Top story body content.",
		)
		self.older_news = News.objects.create(
			heading="Older Sector News",
			top_news=False,
			news="Older story body content.",
		)
		self.newer_news = News.objects.create(
			heading="Newer Sector News",
			top_news=False,
			news="Newer story body content.",
		)

	def test_news_model_has_no_published_on_field(self):
		with self.assertRaises(FieldDoesNotExist):
			News._meta.get_field("published_on")

	def test_news_listing_excludes_dates_and_orders_latest_first(self):
		response = self.client.get("/news/", secure=True)
		self.assertEqual(response.status_code, 200)
		html = response.content.decode("utf-8")
		self.assertNotIn("list-article-date", html)
		self.assertIn(self.top_news.heading, html)
		self.assertIn(self.newer_news.heading, html)
		self.assertIn(self.older_news.heading, html)
		self.assertLess(html.index(self.newer_news.heading), html.index(self.older_news.heading))

	def test_news_detail_excludes_dates(self):
		response = self.client.get(f"/news/{self.newer_news.id}/", secure=True)
		self.assertEqual(response.status_code, 200)
		html = response.content.decode("utf-8")
		self.assertNotIn("list-article-date", html)
		self.assertIn(self.newer_news.heading, html)
		self.assertIn("Newer story body content.", html)


