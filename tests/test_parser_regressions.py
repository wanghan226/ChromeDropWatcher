import html
import json
import unittest
from unittest.mock import Mock

from chrome_drop_watcher import (
    Product,
    enrich_product,
    normalize_url,
    parse_category_products,
    parse_product_detail,
    parse_products,
    parse_shop_entries,
)


def jsonld(payload):
    return '<script type="application/ld+json">' + json.dumps(payload) + '</script>'


def item_list(items):
    return {"@type": "ItemList", "itemListElement": items}


class ProductParserRegressionTests(unittest.TestCase):
    def test_nested_list_items_resolve_relative_urls_and_merge_metadata(self):
        source = jsonld({"@graph": [{
            "@type": ["Thing", "ItemList"],
            "itemListElement": [
                {"@type": "ListItem", "item": {"@type": "Product", "url": "foti-socks/PID1.html"}},
                {"@type": "ListItem", "item": "/socks/logo-socks/PID2.html"},
                {"@type": "ListItem", "item": {"@id": "//www.chromehearts.com/socks/sport/PID3.html"}},
            ],
        }]}) + '''<span class="product-metadata" data-pid="PID1"
            data-name="FOTI SOCKS" data-price="255" data-category="Socks"></span>'''

        products = {p.key: p for p in parse_products(source, "https://www.chromehearts.com/socks/")}

        self.assertEqual(set(products), {"PID1", "PID2", "PID3"})
        self.assertEqual(products["PID1"].url, "https://www.chromehearts.com/socks/foti-socks/PID1.html")
        self.assertEqual(products["PID1"].name, "FOTI SOCKS")
        self.assertEqual(products["PID1"].price, "$255")
        self.assertEqual(products["PID2"].url, "https://www.chromehearts.com/socks/logo-socks/PID2.html")
        self.assertEqual(products["PID3"].url, "https://www.chromehearts.com/socks/sport/PID3.html")

    def test_default_variant_size_is_only_used_on_the_detail_page(self):
        source = ('<span class="product-metadata" data-pid="P1" data-name="Top" '
                  'data-defaultvariant-size="M"></span>')
        self.assertEqual(parse_category_products(source)[0].sizes, ())
        self.assertEqual(parse_product_detail(source).sizes, ("M",))

    def test_valid_json_entities_do_not_corrupt_json_string(self):
        source = jsonld(item_list([{
            "url": "/socks/foti/PID1.html?a=1&b=2",
            "name": "A &quot;quoted&quot; name",
        }]))
        products = parse_products(source)
        self.assertEqual([p.key for p in products], ["PID1"])
        self.assertEqual(products[0].url, "https://www.chromehearts.com/socks/foti/PID1.html?a=1&b=2")

    def test_html_encoded_json_remains_supported(self):
        source = '<script type="application/ld+json">' + html.escape(json.dumps(
            item_list([{"url": "/socks/foti/PID1.html"}])
        )) + '</script>'
        self.assertEqual([p.key for p in parse_products(source)], ["PID1"])

    def test_invalid_json_values_cannot_become_fake_products(self):
        values = [None, False, 123, [], {}, "javascript:alert(1)", "data:text/plain,abc", "#product", "https://[invalid"]
        source = jsonld(item_list([{"url": value} for value in values]))
        self.assertEqual(parse_products(source), [])

    def test_malformed_script_does_not_discard_later_valid_script(self):
        source = '<script type="application/ld+json">{broken</script>'
        source += jsonld(None) + jsonld({"@type": None, "itemListElement": None})
        source += jsonld(item_list({"url": "/socks/foti/PID1.html"}))
        self.assertEqual([p.key for p in parse_products(source)], ["PID1"])

    def test_url_resolution_rejects_unsupported_and_malformed_urls(self):
        self.assertEqual(normalize_url("../foti/PID1.html", "https://www.chromehearts.com/shop/socks/"),
                         "https://www.chromehearts.com/shop/foti/PID1.html")
        for value in (None, "", "file:///etc/passwd", "javascript:void(0)", "https://[invalid"):
            with self.subTest(value=value):
                self.assertEqual(normalize_url(value), "")

    def test_repeated_navigation_keeps_single_entry_with_nested_label(self):
        source = '''<a class="b-dropdown-menu_item" id="socks" href="/socks"><span>Socks</span></a>
            <a class="b-dropdown-menu_item" id="socks-mobile" href="/socks">Socks</a>'''
        entries = parse_shop_entries(source)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "socks")
        self.assertEqual(entries[0].label, "Socks")


class CategoryValidationTests(unittest.TestCase):
    def test_recognized_products_are_accepted_with_relative_url(self):
        source = jsonld(item_list([{"url": "foti/PID1.html"}]))
        products = parse_category_products(source, "https://www.chromehearts.com/socks/")
        self.assertEqual(products[0].url, "https://www.chromehearts.com/socks/foti/PID1.html")

    def test_empty_catalog_requires_both_directory_markup_and_explicit_empty_list(self):
        source = '<div class="container search-results cgid-socks"></div>' + jsonld(item_list([]))
        self.assertEqual(parse_category_products(source), [])
        source = '<div id="product-search-results"></div>' + jsonld({"@graph": [item_list([])]})
        self.assertEqual(parse_category_products(source), [])

    def test_unknown_page_and_incomplete_catalog_do_not_establish_empty_baseline(self):
        for source in (
            "", "<html><title>Verify you are human</title></html>",
            '<a class="b-dropdown-menu_item" href="/socks">Socks</a>',
            '<div class="search-results"><div class="product-grid"></div></div>',
            jsonld(item_list([])),
            '<div class="search-results"></div>' + jsonld(item_list(None)),
            '<div class="search-results"></div>' + jsonld(item_list([{"url": None}])),
            '<div class="search-results"></div>' + jsonld([item_list([]), item_list([{"url": None}])]),
        ):
            with self.subTest(source=source):
                self.assertEqual(parse_products(source), [])
                with self.assertRaises(RuntimeError):
                    parse_category_products(source)


class ProductDetailRegressionTests(unittest.TestCase):
    def test_size_buttons_with_void_and_self_closing_children_do_not_leak_text(self):
        source = '''<button class="size-attribute"><span>M</span><img src="icon.png"><br></button>
            <p>ADD TO CART</p>
            <button class="size-attribute"><span>L</span><img src="icon.png" /></button>
            <p>SHIPPING DETAILS</p>'''
        self.assertEqual(parse_product_detail(source).sizes, ("M", "L"))

    def test_size_aria_labels_take_precedence_over_availability_text(self):
        source = '''<button class="size-attribute" aria-label="Select Size M">
            <span>M</span><span class="sr-only">Sold out</span></button>
            <button class="size-attribute" aria-label="Select Size L" />
            <button class="size-attribute" aria-label="Select Size"><span>XL</span></button>'''
        self.assertEqual(parse_product_detail(source).sizes, ("M", "L", "XL"))

    def test_canonical_and_image_urls_resolve_and_invalid_image_is_skipped(self):
        source = '''<link rel="alternate canonical" href="/socks/foti/PID1.html">
            <img itemprop="image" src="javascript:invalid">
            <img itemprop="image" data-large-img="/images/product.png?sw=1600&amp;sh=2000">'''
        product = parse_product_detail(source, "https://www.chromehearts.com/old/PID1.html")
        self.assertEqual(product.url, "https://www.chromehearts.com/socks/foti/PID1.html")
        self.assertEqual(product.image_url, "https://www.chromehearts.com/images/product.png?sw=1600&sh=2000")

    def test_enrichment_without_metadata_preserves_known_identity(self):
        original = Product(key="REAL-ID", name="Known product name", price="$255",
                           url="https://www.chromehearts.com/socks/old-slug/URL-ID.html")
        http = Mock()
        http.get_text.return_value = '<img itemprop="image" src="/images/product.png">'
        product = enrich_product(original, http)
        self.assertEqual(product.key, original.key)
        self.assertEqual(product.name, original.name)
        self.assertEqual(product.price, original.price)
        self.assertEqual(product.image_url, "https://www.chromehearts.com/images/product.png")
        http.get_text.assert_called_once_with(original.url)


if __name__ == "__main__":
    unittest.main()
