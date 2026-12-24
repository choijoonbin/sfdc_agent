from hashlib import sha256
from importlib.resources import files
import json
import re
import unittest

from sfdc_agent.prompt_templates import load_baseline_templates, load_versioned_templates, validate_template
from sfdc_agent.screen_tasks import build_screen_task
from sfdc_agent.story_tasks import build_story_task
from tests.test_prompt_templates import template_cases

# A published bundle never changes; a new wording is a new bundle. A mismatch
# here means that a released file was edited.
RELEASED = {
    "v2": "aaa7ab2628994a9267c34f18ed942481b8d7b5c7b1420360744e480ca44f0d26",
    "v3": "65b949c56f86293babb942e658d92bb6c60e0252ecaf362e8e6cebac00891cb5",
}


def digest(version):
    directory = files("sfdc_agent").joinpath(f"prompt_templates_{version}")
    found = sorted((item.name, sha256(item.read_bytes()).hexdigest()) for item in directory.iterdir()
                   if item.name.endswith((".txt", ".json")))
    return sha256(json.dumps(found).encode()).hexdigest()


class PromptBundleV3Tests(unittest.TestCase):
    def setUp(self):
        self.templates = load_versioned_templates("v3")

    def test_released_bundles_are_unchanged(self):
        self.assertEqual({version: digest(version) for version in RELEASED}, RELEASED)

    def test_it_is_complete_and_leaves_the_default_alone(self):
        self.assertEqual(self.templates.keys(), load_baseline_templates().keys())
        for operation, body in self.templates.items():
            validate_template(operation, body)
        contract = json.loads(files("sfdc_agent").joinpath("prompt_templates_v3/contract.json").read_text("utf-8"))
        self.assertEqual(contract["baseline"], "NOVA Prompt v1.0.2")

    def test_no_text_is_fitted_to_one_planning_document(self):
        for operation, body in self.templates.items():
            with self.subTest(operation=operation):
                self.assertEqual(re.findall(r"\b\d+(?:\.\d+)?\s?px\b", body), [], "a measured size belongs to the source")
                self.assertEqual(re.findall(r"(?<![\d:.])I?\d{1,6}:\d{1,7}(?![\d:])", body), [], "a node ID of a document")
                self.assertEqual(re.findall(r"\b[A-Z]{1,4}\d{6,}\b", body), [], "a screen code")
                self.assertNotRegex(body, r"(?i)service.number|\bskt|36 approved|v1\.9|v1\.0\.\d")

    def test_every_task_still_renders(self):
        for name, (operation, fields) in template_cases().items():
            with self.subTest(case=name):
                build = build_story_task if operation.startswith("story.") else build_screen_task
                text = build(operation, fields, templates=self.templates)
                # The sample evidence itself quotes one variable; it has to stay as text.
                self.assertEqual(set(re.findall(r"\{\{([a-z_]+)\}\}", text)) - {"literal_evidence"}, set())

    def test_it_states_what_the_checks_of_the_application_require(self):
        generate, story, review = (self.templates[name] for name in ("screen.generate", "story.analysis", "screen.review-plan"))
        self.assertIn("### Unstated items", generate)
        self.assertNotIn("maps the close affordance to `dismissible`", generate + self.templates["screen.repair"])
        self.assertNotIn("Figma get_screenshot", generate)
        self.assertIn("omit width and record it", generate)
        self.assertIn("return `transitions: []`", story)
        self.assertNotIn('"label":"확인"', story)
        self.assertIn('"reason":"one reason value listed in findingContract"', review)


if __name__ == "__main__":
    unittest.main()
