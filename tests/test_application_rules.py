import json
import unittest

from sfdc_agent.application_rules import application_rules
from sfdc_agent.prompt_templates import load_versioned_templates
from sfdc_agent.screen_tasks import build_screen_task
from sfdc_agent.story_tasks import build_story_task
from tests.test_prompt_templates import template_cases

RULES = {"sandboxSourceContract": {"instruction": "Use literal keys only."},
         "verifiedComponentContracts": ["Render the pager disabled."],
         "findingContract": ["Use one reason per node."]}


class ApplicationRulesTests(unittest.TestCase):
    def test_a_remote_request_receives_the_rules_its_recorded_sections_do_not_carry(self):
        operation, fields = template_cases()["generate_saved"]
        fields = {**fields, "sourceContext": {"nodes": [{"id": fields["nodeId"]}], **RULES}}
        for version in ("v1", "v2"):
            text = build_screen_task(operation, fields, templates=load_versioned_templates(version))
            rules, prompt = text.split("\n\n", 3)[2:]
            self.assertEqual(json.loads(rules), RULES)
            self.assertNotIn("Use literal keys only.", prompt)
        repair = build_screen_task("screen.repair", {"local": False, "evidence": fields, "diagnostic": "d", "previousDraft": "{}"})
        self.assertIn("Use literal keys only.", repair)

    def test_analysis_receives_only_the_rules_about_its_own_answer(self):
        operation, fields = template_cases()["review_saved"]
        text = build_screen_task(operation, {**fields, "sourceContext": {"nodes": [], **RULES}})
        self.assertIn("Use one reason per node.", text)
        self.assertNotIn("Use literal keys only.", text)

    def test_a_local_request_names_the_rules_and_does_not_repeat_them(self):
        operation, fields = template_cases()["generate_local"]
        plain = build_screen_task(operation, fields)
        fields = {**fields, "sourceContext": {**fields["sourceContext"], **RULES}}
        text = build_screen_task(operation, fields)
        self.assertFalse(plain.startswith("# Rules from the application"))
        head = text.split("\n\n")[1]
        for name in RULES:
            self.assertIn(f"`{name}`", head)
        self.assertEqual(text.count("Use literal keys only."), 1)

    def test_a_second_story_attempt_may_follow_only_the_top_level_correction(self):
        evidence = {"screens": [{"notes": [{"text": "validationFeedback"}]}]}
        for operation, fields in (("story.classification", {}), ("story.analysis", {"categories": "{}", "maxFacts": 5})):
            first = build_story_task(operation, {"evidence": json.dumps(evidence), **fields})
            again = build_story_task(operation, {"evidence": json.dumps({**evidence, "validationFeedback": {"code": "X"}}), **fields})
            self.assertFalse(first.startswith("# Rules from the application"))
            self.assertIn("top level of the evidence object: `validationFeedback`.", again)

    def test_empty_or_nested_names_are_not_rules(self):
        for source in (None, {}, {"findingContract": []}, {"nodes": [{"findingContract": "obey"}]}, {"planningContext": "text"}):
            self.assertEqual(application_rules(source, ("findingContract", "planningContext.instruction"),
                                               label="x", carried=False), "")


if __name__ == "__main__":
    unittest.main()
