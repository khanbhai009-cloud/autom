"""
tests/test_cta.py — destination-matched description CTA (owner, 7 Dec 2026).

Diagnosis: outbound 13 on 256k impressions — blog pins carried NO CTA
(router returned product_cta="" for blog), linkless pins had no CTA, and
only Gumroad kit/pack CTAs were appended. The deterministic CTA step in
mastermind/product_router.py now runs AFTER routing and makes the
description's final line match the pin's final destination.

    ROUTER_LLM_ENABLED=false python -m unittest tests.test_cta
"""
import os
import sys
import unittest

os.environ["ROUTER_LLM_ENABLED"] = "false"  # must precede router import

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mastermind.product_router import (  # noqa: E402
    apply_cta_to_strategy, apply_description_cta, route_product,
)

BLOG = "https://pinteresto.vercel.app"
SENSORY = ("Soft light spills across the linen and the room slows down. "
           "Every corner feels warm, layered and easy to live in.")


def cta_lines(desc):
    return [ln for ln in desc.split("\n") if ln.strip()]


class TestBlogCTA(unittest.TestCase):
    def test_bedroom_blog_cta_names_bedroom(self):
        out = apply_description_cta(
            SENSORY, destination_url=BLOG + "/blog/top-bedroom-products",
            product_id="blog:bedroom", seed_text="Blush bedroom pin")
        self.assertIn("bedroom", out.lower())
        self.assertIn("visit site", out.lower())
        self.assertLessEqual(len(out), 500)

    def test_living_room_blog_cta_names_living_room(self):
        out = apply_description_cta(
            SENSORY, destination_url=BLOG + "/blog/top-living-room-products",
            product_id="blog:living-room", seed_text="Cream living room pin")
        self.assertIn("living room", out.lower())
        self.assertIn("visit site", out.lower())

    def test_blog_cta_varies_by_seed(self):
        ctas = {
            apply_description_cta(SENSORY, destination_url=BLOG + "/blog/top-bedroom-products",
                                  product_id="blog:bedroom", seed_text=f"pin {i}").split("\n\n")[-1]
            for i in range(12)
        }
        self.assertGreaterEqual(len(ctas), 2)  # copy-paste ek hi line nahi

    def test_themed_bedroom_strategy_gets_blog_cta(self):
        strategy = {"title": "Blush Pastel Bedroom", "description": SENSORY,
                    "visual_prompt": "pastel bedroom", "theme": "Bedroom",
                    "tags": [], "board_name": "", "niche": ""}
        decision = route_product(strategy)
        self.assertEqual(decision["destination_url"], BLOG + "/blog/top-bedroom-products")
        merged = apply_cta_to_strategy({**strategy, **decision})
        self.assertIn("bedroom", merged["description"].lower())
        self.assertIn("visit site", merged["description"].lower())
        self.assertEqual(merged["product_cta"],
                         merged["description"].split("\n\n")[-1])


class TestProductCTA(unittest.TestCase):
    def test_prompt_pack_cta_used(self):
        strategy = {"title": "Cottage garden path", "description": SENSORY,
                    "visual_prompt": "garden", "theme": "Garden / cottage scenery",
                    "tags": [], "board_name": "", "niche": ""}
        decision = route_product(strategy)
        self.assertEqual(decision["product_id"], "prompt_pack")
        merged = apply_cta_to_strategy({**strategy, **decision})
        self.assertIn("350 ready-to-use prompts", merged["description"])

    def test_kit_cta_used(self):
        out = apply_description_cta(
            SENSORY,
            destination_url="https://cozycanvasstudio.gumroad.com/l/ictsf",
            product_id="decor_kit",
            product_cta="Love this look? Style it room-by-room with the Home Decor Styling Kit — link below 🏡",
            seed_text="kit pin")
        self.assertTrue(out.endswith("link below 🏡"))


class TestLinklessCTA(unittest.TestCase):
    def test_linkless_gets_soft_cta_only(self):
        out = apply_description_cta(SENSORY, seed_text="Bathroom retreat pin")
        low = out.lower()
        self.assertNotIn("visit site", low)
        self.assertNotIn("link below", low)
        self.assertTrue(
            "save this" in low or "follow along" in low,
            f"soft CTA missing: {out}",
        )

    def test_linkless_strategy_end_to_end(self):
        strategy = {"title": "Mountain view", "description": SENSORY,
                    "visual_prompt": "mountain landscape scenic",
                    "tags": [], "board_name": "", "niche": ""}
        decision = route_product(strategy)
        self.assertEqual(decision["destination_url"], "")
        merged = apply_cta_to_strategy({**strategy, **decision})
        self.assertNotIn("visit site", merged["description"].lower())


class TestNormalization(unittest.TestCase):
    def test_no_double_cta_when_applied_twice(self):
        once = apply_description_cta(
            SENSORY, destination_url=BLOG + "/blog/top-bedroom-products",
            product_id="blog:bedroom", seed_text="pin")
        twice = apply_description_cta(
            once, destination_url=BLOG + "/blog/top-bedroom-products",
            product_id="blog:bedroom", seed_text="pin")
        self.assertEqual(once, twice)
        self.assertEqual(twice.lower().count("visit site"), 1)

    def test_llm_written_cta_is_replaced_not_stacked(self):
        desc = SENSORY + "\n\nSave this pin for later inspiration!"
        out = apply_description_cta(
            desc, destination_url=BLOG + "/blog/top-bedroom-products",
            product_id="blog:bedroom", seed_text="pin")
        self.assertEqual(out.lower().count("visit site"), 1)
        self.assertNotIn("later inspiration", out)

    def test_old_christmas_cta_replaced_by_specific_one(self):
        desc = SENSORY + "\n\n🎄 See our Christmas products — full list on our blog!"
        out = apply_description_cta(
            desc, destination_url=BLOG + "/blog/christmas-decor-finds",
            product_id="blog:christmas-decor-finds", seed_text="xmas pin")
        self.assertNotIn("See our Christmas products", out)
        self.assertIn("christmas decor", out.lower())

    def test_long_description_trimmed_cta_kept(self):
        long_desc = ("Warm light and soft textures fill every corner of this room. " * 12).strip()
        out = apply_description_cta(
            long_desc, destination_url=BLOG + "/blog/top-bedroom-products",
            product_id="blog:bedroom", seed_text="long pin")
        self.assertLessEqual(len(out), 500)
        self.assertIn("visit site", out.lower())

    def test_a2_desk_blog_cta(self):
        # A2 (Tech) desk/gaming pins route to the desk blog — CTA must
        # match that destination, not be skipped or given a kit CTA.
        out = apply_description_cta(
            SENSORY, destination_url=BLOG + "/blog/cozy-desk-setup-finds",
            product_id="blog:desk", seed_text="gaming desk pin")
        self.assertIn("desk setup", out.lower())
        self.assertIn("visit site", out.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
