import unittest
from types import SimpleNamespace

from chrome_drop_watcher import (
    format_status_message,
    is_check_command,
    parse_product_detail,
    parse_products,
    parse_shop_entries,
)


HOME_SNIPPET = """
<div class="b-dropdown-menu">
  <a href="/baccarat" id="baccarat" class="b-dropdown-menu_item dropdown-link">Baccarat</a>
</div>
<div class="b-dropdown-menu">
  <a href="/scents" id="scents" class="b-dropdown-menu_item dropdown-link">Scents</a>
</div>
<div class="b-dropdown-menu has-sub-menu">
  <a href="javascript:void(0);" id="underwear" class="b-dropdown-menu_item dropdown-link">Underwear</a>
</div>
<div class="b-dropdown-menu">
  <a href="/boxers-leggings" id="BOXERS-LEGGINGS" class="b-dropdown-menu_item dropdown-link">BOXERS &amp; LEGGINGS</a>
</div>
<div class="b-dropdown-menu">
  <a href="/socks" id="socks" class="b-dropdown-menu_item dropdown-link">Socks</a>
</div>
<div class="b-dropdown-menu">
  <a href="/new-release" id="new-release" class="b-dropdown-menu_item dropdown-link">New Release</a>
</div>
"""


PRODUCT_SNIPPET = """
<script type="application/ld+json">
{
  "@context": "http://schema.org/",
  "@type": "ItemList",
  "itemListElement": [
    {"@type": "ListItem", "position": 1, "url": "https://www.chromehearts.com/socks/foti-socks/DEMO-SKU-01.html"}
  ]
}
</script>
<span class="product-metadata d-none"
  data-pid="DEMO-SKU-01"
  data-name="FOTI SOCKS"
  data-price="255.00"
  data-brand="CHROMEHEARTS"
  data-category="Socks"></span>
"""


PRODUCT_DETAIL_SNIPPET = """
<link rel="canonical" href="https://www.chromehearts.com/socks/foti-socks/DEMO-SKU-01.html"/>
<div class="container product-detail" data-pid="DEMO-SKU-01">
  <span class="product-metadata d-none"
    data-pid="DEMO-SKU-01"
    data-name="FOTI SOCKS"
    data-price="255.00"
    data-brand="CHROMEHEARTS"
    data-category="Socks"></span>
  <div class="primary-images">
    <img class="image-full-product d-block img-fluid"
      data-large-img="https://www.chromehearts.com/dw/image/v2/BFBV_PRD/example.png?sw=1600&amp;sh=2000"
      src="https://www.chromehearts.com/dw/image/v2/BFBV_PRD/example.png?sw=540&amp;sh=675"
      itemprop="image" />
  </div>
  <button class="swatch-attribute size-attribute" aria-label="Select Size M">
    <span class="size-value">M</span>
  </button>
  <button class="swatch-attribute size-attribute" aria-label="Select Size L">
    <span class="size-value">L</span>
  </button>
</div>
"""


class ParserTests(unittest.TestCase):
    def test_parse_shop_entries(self):
        entries = parse_shop_entries(HOME_SNIPPET)

        self.assertEqual([entry.key for entry in entries], [
            "baccarat",
            "scents",
            "underwear",
            "boxers-leggings",
            "socks",
            "new-release",
        ])
        self.assertEqual(entries[-1].label, "New Release")
        self.assertEqual(entries[-1].href, "/new-release")

    def test_parse_products(self):
        products = parse_products(PRODUCT_SNIPPET)

        self.assertEqual(len(products), 1)
        self.assertEqual(products[0].key, "DEMO-SKU-01")
        self.assertEqual(products[0].name, "FOTI SOCKS")
        self.assertEqual(products[0].price, "$255")
        self.assertEqual(products[0].category, "Socks")
        self.assertEqual(
            products[0].url,
            "https://www.chromehearts.com/socks/foti-socks/DEMO-SKU-01.html",
        )

    def test_parse_product_detail(self):
        product = parse_product_detail(PRODUCT_DETAIL_SNIPPET)

        self.assertEqual(product.key, "DEMO-SKU-01")
        self.assertEqual(product.name, "FOTI SOCKS")
        self.assertEqual(product.price, "$255")
        self.assertEqual(product.category, "Socks")
        self.assertEqual(product.sizes, ("M", "L"))
        self.assertEqual(
            product.image_url,
            "https://www.chromehearts.com/dw/image/v2/BFBV_PRD/example.png?sw=1600&sh=2000",
        )
        self.assertEqual(
            product.url,
            "https://www.chromehearts.com/socks/foti-socks/DEMO-SKU-01.html",
        )

    def test_is_check_command(self):
        self.assertTrue(is_check_command("/check"))
        self.assertTrue(is_check_command("/check please"))
        self.assertTrue(is_check_command("/check@example_bot"))
        self.assertFalse(is_check_command("/start"))
        self.assertFalse(is_check_command("check"))

    def test_format_status_message(self):
        config = SimpleNamespace(interval=300, jitter=8, monitor_baseline_products=True)
        state = {
            "last_checked_at": "2000-01-01T00:00:00+00:00",
            "last_shop_entries": [{"key": "socks", "label": "Socks"}],
            "last_unexpected_shop_entries": [],
            "product_baseline_initialized": True,
        }

        message = format_status_message(config, state)

        self.assertIn("Chrome Drop Watcher", message)
        self.assertIn("Bot: running", message)
        self.assertIn("Shop entries: 1", message)
        self.assertIn("Unexpected entries: none", message)
        self.assertIn("Product monitor: on", message)
        self.assertIn("Product baseline: ready", message)


if __name__ == "__main__":
    unittest.main()
