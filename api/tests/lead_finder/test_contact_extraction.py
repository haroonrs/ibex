import unittest

from ibex_api.modules.lead_finder.tools.contact_extraction import clean_email, extract_contacts, is_linkedin_url


def cf_encode(email: str, key: int = 0x42) -> str:
    return f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in email)


class ContactExtractionTests(unittest.TestCase):
    def test_email_in_body_is_found_when_the_footer_has_only_a_phone(self):
        html = """<html><body><main><h2>Contact</h2><a href="mailto:Hello@Cafe.com?subject=Hi">Email us</a></main>
        <footer>Call (949) 555-0100</footer></body></html>"""

        data = extract_contacts(html, "https://cafe.com")

        self.assertEqual(data["emails"], {"hello@cafe.com"})
        self.assertTrue(data["phones"])

    def test_cloudflare_protected_and_obfuscated_emails_are_decoded(self):
        html = f"""<html><body>
        <a href="/cdn-cgi/l/email-protection#{cf_encode('info@salon.com')}">[email&#160;protected]</a>
        <span class="__cf_email__" data-cfemail="{cf_encode('owner@salon.com')}">[email protected]</span>
        <p>Bookings: bookings [at] salon [dot] com</p></body></html>"""

        data = extract_contacts(html, "https://salon.com")

        self.assertEqual(data["emails"], {"info@salon.com", "owner@salon.com", "bookings@salon.com"})

    def test_junk_addresses_are_dropped(self):
        self.assertIsNone(clean_email("logo@2x.png"))
        self.assertIsNone(clean_email("user@example.com"))
        self.assertIsNone(clean_email("abc123@sentry-next.wixpress.com"))
        self.assertEqual(clean_email("mailto:Info@Cafe.com."), "info@cafe.com")

    def test_only_linkedin_hosts_count_as_linkedin(self):
        html = """<footer><a href="https://www.instagram.com/cafe?ref=linkedin.com">IG</a>
        <a href="https://www.linkedin.com/company/cafe">in</a></footer>"""

        data = extract_contacts(html, "https://cafe.com")

        self.assertEqual(data["linkedin_urls"], {"https://www.linkedin.com/company/cafe"})
        self.assertFalse(is_linkedin_url("https://www.instagram.com/x"))
        self.assertTrue(is_linkedin_url("linkedin.com/in/jane"))


if __name__ == "__main__":
    unittest.main()
