from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from .admin import LicenseRequestAdmin, get_price_autofill_script


class AdminEscapingTests(SimpleTestCase):
    @patch("products.admin.PrintTemplate.objects.all")
    def test_price_data_cannot_close_script_element(self, templates):
        templates.return_value = [SimpleNamespace(
            material="paper", size="A4", retail_price=10,
            prodigi_sku='</script><script>alert(1)</script>', sku_suffix="safe",
        )]
        rendered = str(get_price_autofill_script())
        self.assertNotIn('</script><script>alert(1)', rendered)
        self.assertIn('\\u003C/script\\u003E', rendered)

    def test_document_link_attributes_and_labels_are_escaped(self):
        document = SimpleNamespace(
            file=SimpleNamespace(url='https://example.com/" onmouseover="alert(1)'),
            get_doc_type_display=lambda: '<img src=x onerror=alert(1)>',
        )
        obj = SimpleNamespace(licence_documents=SimpleNamespace(order_by=lambda *args: [document]))
        rendered = str(LicenseRequestAdmin.licence_documents_links(None, obj))
        self.assertNotIn('<img', rendered)
        self.assertIn('&quot;', rendered)
